//! Streaming partition-level upsert.
//!
//! For each affected partition: build a PK hash set over the incoming rows, stream the
//! partition's existing Parquet files a row group at a time, drop rows whose PK is being
//! replaced, write survivors plus the new rows through a stats-producing writer, and
//! collect Add/Remove actions. All partitions land in a single `CommitBuilder` commit.
//!
//! No DataFusion, no join, no spill. Within a partition, files are read and filtered by
//! up to `max_parallel_files` concurrent readers feeding one writer task through a
//! channel; every surviving batch holds byte-budget permits from decode until it has
//! been handed to the write buffer, so decompressed survivor data in flight never
//! exceeds the budget no matter what the product of the parallelism knobs is. Before a
//! reader fetches anything it also takes a fetch-budget permit for the largest
//! compressed row group it will pull from storage, which the decode budget cannot see.
//! All budgets are enforced twice: per call (the `UpsertOptions` knobs) and per process
//! ([`ProcessLimits`]), because production runs many upserts concurrently as threads in
//! one worker process.
//!
//! The source is held exactly once: partition membership is planned as row selections
//! (`RowSel`) into the caller's cast batches, and a partition's rows are materialised
//! only inside its worker -- transiently for the PK set (narrow columns) and the final
//! write. Peak memory is bounded by `source (1x, shared with the caller)
//!  + max_parallel_partitions * (one partition's slice + PK set + write buffer)
//!  + max_buffered_bytes + max_fetch_bytes`, and the source term is guarded by
//! [`crate::limits::check_source_size`]. The write buffer is about one
//! `target_file_size` per partition worker (see `crate::writer`).

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Instant;

use arrow_array::{Array, ArrayRef, RecordBatch, StringArray, UInt32Array};
use arrow_cast::{cast_with_options, CastOptions};
use arrow_row::{RowConverter, SortField};
use arrow_schema::{DataType, Field, Schema, SchemaRef};
use arrow_select::filter::filter_record_batch;
use arrow_select::take::{take, take_record_batch};
use delta_kernel::expressions::Scalar;
use deltalake::kernel::transaction::{CommitBuilder, CommitProperties};
use deltalake::kernel::{Action, Add, LogicalFileView, MetadataExt as _, Remove, StructType};
use deltalake::protocol::checkpoints::{cleanup_metadata, create_checkpoint};
use deltalake::protocol::{DeltaOperation, SaveMode};
use deltalake::table::config::TablePropertiesExt;
use deltalake::table::state::DeltaTableState;
use deltalake::writer::RecordBatchWriter;
use deltalake::{DeltaTable, ObjectStore, PartitionFilter, PartitionValue, Path};
use futures::{StreamExt, TryStreamExt};
use metrics::{counter, histogram};
use parquet::arrow::arrow_reader::ArrowReaderMetadata;
use parquet::arrow::async_reader::{ParquetObjectReader, ParquetRecordBatchStream};
use parquet::arrow::ParquetRecordBatchStreamBuilder;
use parquet::arrow::ProjectionMask;
use parquet::file::metadata::ParquetMetaData;
use serde_json::Value;
use tokio::sync::{mpsc, OwnedSemaphorePermit, Semaphore};
use tracing::{debug, info, instrument, warn};

use crate::errors::{Error, Result};
use crate::limits::{
    check_source_size, estimate_hash_copy_bytes, estimate_pk_set_bytes, resolve_max_source_bytes,
    Budget, ProcessLimits, SourceFootprint,
};
use crate::pkhash::{cache_signature, KeyHasher};
use crate::pkindex::format::Partition;
use crate::pkindex::naming::{parse_data_file, SegmentId};
use crate::pkindex::resolve::{
    resolve, CacheLookup, CandidateFile, Carry, IndexDecision, PartitionPlan, ReadStats,
};
use crate::pkindex::write::{
    learned_entry, partition_of, Fallbacks, IndexedEntry, OutputKeys, PartitionIndexOutcome,
    SegmentAssembly, UpsertIndex,
};
use crate::pkindex::PkIndexMode;
use crate::pkset::PkSet;
use crate::probecache::{file_key, sorted_intersect, CollectedKeys, KeyCollector, ProbeCache};
use crate::readahead::{max_row_group_pair_fetch_bytes, ReadAheadStore};
use crate::schema::{cast_to_schema, unknown_columns};
use crate::smallfile::{fetch_small_file, reads_whole, SmallFileStore};
use crate::writer::StreamingWriter;

mod cross;
use cross::CrossPartition;

/// One logical group of work: a partition value (or the whole table when unpartitioned).
const WHOLE_TABLE: &str = "__deltalite_whole_table__";

/// First-iteration pre-decode budget reservation for full-width row groups; adapts to
/// the observed batch size after the first decode.
pub(crate) const INITIAL_DECODE_ESTIMATE_BYTES: usize = 4 * 1024 * 1024;
/// First-iteration pre-decode reservation for narrow PK-column probe batches.
pub(crate) const INITIAL_PROBE_ESTIMATE_BYTES: usize = 256 * 1024;

/// Default per-call fetch budget. Readers of ordinary files (a few MB per row group)
/// never wait on it at the default `max_parallel_files`; readers of files whose single
/// row group is tens of MB do.
pub const DEFAULT_MAX_FETCH_BYTES: usize = 128 * 1024 * 1024;

/// Tail bytes fetched when a data file is opened. Without a hint parquet reads the
/// 8-byte trailer first and the metadata second: two round trips per open. 64 KiB covers
/// the footer of a file with on the order of a hundred columns, and over-fetching on a
/// small file costs bytes, which are cheap, not a round trip, which is not.
const FOOTER_SIZE_HINT: usize = 64 * 1024;
/// Largest file a reader of every column fetches in one request (see [`FileRead`]).
const WHOLE_FILE_READ_MAX: usize = 8 * 1024 * 1024;

/// What a reader reads of a data file, which decides when it fetches the file in one GET.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum FileRead {
    /// Some columns (the probe): only a file the footer read already holds is read whole.
    Columns,
    /// Every column (a rewrite or a compaction): the reader fetches the whole file anyway,
    /// so a file up to [`WHOLE_FILE_READ_MAX`] (and the fetch cap) costs one request
    /// instead of a footer read plus the data reads.
    AllColumns,
}

/// Read batch size (in rows) that keeps a decoded batch near `target_bytes`, derived from
/// the widest row group's average *uncompressed* bytes/row.
///
/// A batch never spans more than one row group, so `total_byte_size / num_rows` upper-bounds
/// the per-row content a batch decodes. Sizing the read by this bounds a batch's resident
/// footprint by content rather than by a fixed row count, so a tenant syncing wide or highly
/// compressible rows can't inflate a single decoded batch far past the pre-decode reservation
/// (which would otherwise sit unaccounted while the reader tops its permit up). Clamped to
/// `[1, cap]`; falls back to `cap` when metadata carries no usable sizes.
pub(crate) fn byte_bounded_batch_rows(
    meta: &ParquetMetaData,
    target_bytes: usize,
    cap: usize,
) -> usize {
    let max_bytes_per_row = meta
        .row_groups()
        .iter()
        .filter(|rg| rg.num_rows() > 0)
        .map(|rg| (rg.total_byte_size().max(0) as usize).div_ceil(rg.num_rows() as usize))
        .max()
        .unwrap_or(0);
    batch_rows_for_bytes_per_row(max_bytes_per_row, target_bytes, cap)
}

/// Rows that fit `target_bytes` at `max_bytes_per_row`, clamped to `[1, cap]`. Split out
/// from `byte_bounded_batch_rows` so the sizing arithmetic is unit-testable without a
/// `ParquetMetaData`. A zero bytes/row (no usable metadata) falls back to the full `cap`.
fn batch_rows_for_bytes_per_row(
    max_bytes_per_row: usize,
    target_bytes: usize,
    cap: usize,
) -> usize {
    let cap = cap.max(1);
    if max_bytes_per_row == 0 {
        return cap;
    }
    (target_bytes / max_bytes_per_row).clamp(1, cap)
}

/// Compressed bytes the async reader fetches for the largest row group of a file,
/// counting only the leaf columns under the projected root columns (`None` = all). The
/// reader requests every projected column chunk of a row group at once and keeps them
/// until the row group is decoded, so this is what one reader holds.
pub(crate) fn max_row_group_fetch_bytes(meta: &ParquetMetaData, roots: Option<&[usize]>) -> usize {
    let schema = meta.file_metadata().schema_descr();
    meta.row_groups()
        .iter()
        .map(|rg| {
            rg.columns()
                .iter()
                .enumerate()
                .filter(|(leaf, _)| {
                    roots.is_none_or(|r| r.contains(&schema.get_column_root_idx(*leaf)))
                })
                .map(|(_, c)| c.byte_range().1 as usize)
                .sum::<usize>()
        })
        .max()
        .unwrap_or(0)
}

/// How the set of existing files to rewrite is chosen within each affected partition.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub enum PruneStrategy {
    /// Rewrite every live file in the partition.
    None,
    /// Skip files whose Add-action statistics *prove* they hold no match: min/max
    /// disjointness on the first PK column, or a PK column that is entirely NULL
    /// (`nullCount == numRecords`; SQL NULL never matches). Zero extra I/O, but
    /// approximate-conservative: with random UUID keys min/max excludes nothing.
    Stats,
    /// `Stats` first, then read ONLY the PK column(s) of each surviving file (Parquet
    /// projection pushdown) and probe them against the source PK set, skipping files
    /// with zero matches. Exact, like MERGE's join-based file selection, at the cost of
    /// one streamed pass over one narrow column per candidate file. With random UUID
    /// keys (whose min/max stats prune nothing), this is what keeps bytes written
    /// identical to MERGE instead of rewriting every candidate file.
    #[default]
    Probe,
}

impl PruneStrategy {
    /// Static label for metrics; never allocate for metric labels (rust/CLAUDE.md).
    pub fn as_str(&self) -> &'static str {
        match self {
            PruneStrategy::None => "none",
            PruneStrategy::Stats => "stats",
            PruneStrategy::Probe => "probe",
        }
    }
}

impl std::str::FromStr for PruneStrategy {
    type Err = Error;

    fn from_str(s: &str) -> Result<Self> {
        match s.to_ascii_lowercase().as_str() {
            "none" => Ok(Self::None),
            "stats" => Ok(Self::Stats),
            "probe" => Ok(Self::Probe),
            other => Err(Error::Generic(format!(
                "unknown prune_strategy '{other}' (expected 'none', 'stats' or 'probe')"
            ))),
        }
    }
}

/// Options controlling a single `upsert` call.
#[derive(Clone)]
pub struct UpsertOptions {
    /// Column names forming the primary key, in order.
    pub primary_keys: Vec<String>,
    /// The partition column the caller believes the table uses; the table's own
    /// metadata remains the source of truth.
    pub partition_key: Option<String>,
    /// Extra `commitInfo` metadata (e.g. `run_uuid` / `batch_index` idempotency tags).
    pub commit_metadata: Option<HashMap<String, Value>>,
    /// Concurrent partition workers within this call. When a batch rewrites many small
    /// files, the partitions spend most of their time waiting on storage round trips, and
    /// up to the process-wide ceiling (8) more of them cut the wall time. The default stays
    /// 2 so that a deltalite upgrade alone changes nothing; the caller raises it.
    pub max_parallel_partitions: usize,
    /// How the rewrite set is chosen. See [`PruneStrategy`].
    pub prune_strategy: PruneStrategy,
    /// How many files a partition worker probes concurrently. Each in-flight probe
    /// holds only a Parquet footer plus one decoded batch of the PK column(s), so the
    /// memory bound is `max_parallel_partitions * probe_concurrency * O(batch of PKs)`
    /// -- a few MB, independent of table size.
    pub probe_concurrency: usize,
    /// Concurrent file readers *within* one partition. Files are independent for the
    /// read->probe->filter stage; a single writer task per partition consumes their
    /// output, so file count and output-file sizing are unchanged by this knob.
    pub max_parallel_files: usize,
    /// Per-call cap (bytes) on decompressed survivor batches in flight across this
    /// call's partition workers and file readers. The process-wide cap in
    /// [`ProcessLimits`] applies on top.
    pub max_buffered_bytes: usize,
    /// Per-call cap (bytes) on compressed row-group data that this call's readers hold
    /// after fetching it from storage and before it is decoded. A reader reserves its
    /// file's largest projected row group before fetching, so a table of large
    /// single-row-group files runs fewer readers at once instead of holding
    /// `max_parallel_files` whole files. A row group larger than the cap still runs, alone.
    /// The process-wide cap in [`ProcessLimits`] applies on top.
    pub max_fetch_bytes: usize,
    /// Read the next row group of a file while the reader decodes the current one (see
    /// `crate::readahead`). A reader then holds up to two row groups, and reserves both
    /// from the fetch budget. A file whose two largest neighbouring row groups do not fit
    /// the fetch budget is read without read-ahead. Off by default.
    pub read_ahead_row_groups: bool,
    /// Commit retry budget handed to `CommitBuilder`.
    pub commit_max_retries: usize,
    /// Row-count granularity for Parquet reads and source-slice writes.
    pub read_batch_size: usize,
    /// Flush the write buffer once it exceeds this many bytes, bounding resident memory
    /// at the cost of more (smaller) output files.
    ///
    /// `None` means "use the table's own `delta.targetFileSize`", falling back to
    /// delta-rs's `DEFAULT_TARGET_FILE_SIZE` (100 MiB) when the table does not set it --
    /// which is what every other delta-rs operation (optimize, merge, delete, update,
    /// write) does. Hardcoding a value here would make `upsert` the one writer that
    /// ignores a table explicitly configured with a different target.
    ///
    /// Note this knob does double duty in deltalite: it shapes output file size *and*
    /// is the write-buffer flush threshold, so it is also a memory knob worth
    /// `max_parallel_partitions x target_file_size` of exposure.
    pub target_file_size: Option<usize>,
    /// Write the source rows (updates and inserts) to their own output files instead of
    /// appending them to the file that receives the survivors of the rewritten files.
    ///
    /// Off, a partition's output holds the copied survivors and the new rows together, so
    /// the next batch that touches any of those new rows must copy every survivor again.
    /// On, such a batch rewrites only the small file of new rows. The cost is up to one
    /// more file per touched partition per upsert. Memory is unchanged: the survivors file
    /// is closed before the first source row is written, as it is at `target_file_size`.
    pub isolate_source_rows: bool,
    /// Close an output row group once its encoded bytes reach this size (`None` closes
    /// row groups only at the encoder's row cap).
    ///
    /// A reader fetches a whole compressed row group before it decodes any of it, so a
    /// table written as one row group per file makes every later upsert hold whole files
    /// per reader. The check runs between written batches, so a row group can pass the
    /// cap by up to one batch.
    pub max_row_group_bytes: Option<usize>,
    /// Ceiling for the source-size guard; `None` resolves from the environment,
    /// `Some(0)` disables. See [`crate::limits::resolve_max_source_bytes`].
    pub max_source_bytes: Option<usize>,
    /// Process-wide concurrency budgets shared with every other concurrent upsert.
    pub limits: Arc<ProcessLimits>,
    /// Cache of the PK hashes of data files (see [`crate::probecache`]). With
    /// `prune_strategy=probe`, a cached file is decided without a read, a probed file that
    /// holds no match is cached, and the files this upsert writes are cached once its
    /// commit lands. `None` probes every candidate file from storage.
    pub probe_cache: Option<Arc<ProbeCache>>,
    /// Columns that order the versions of a key, compared as a tuple. When set, a source
    /// row replaces a matched row only if its order value is greater than or equal to the
    /// stored one; an older source row is not written and the stored row stays. Must not
    /// be null in the source. Empty replaces every matched row.
    pub order_columns: Vec<String>,
    /// How this call uses the persisted PK index (see [`crate::pkindex`]). `Off` reads
    /// and writes nothing and names files as delta-rs does.
    pub pk_index: PkIndexMode,
    /// Index segments read at once while planning.
    pub pk_index_read_concurrency: usize,
    /// Identify a row by its primary key alone, not by its key and partition: a source
    /// row replaces a stored row with its key in ANY partition, and is written to its own
    /// partition (see [`cross`]). Duplicate keys anywhere in the batch are an error, and
    /// `order_columns` is not supported. Without the index's help (see `pk_index`) every
    /// live file of the table is a candidate. No effect on an unpartitioned table or a
    /// key that holds the partition column.
    pub match_across_partitions: bool,
}

impl Default for UpsertOptions {
    fn default() -> Self {
        Self {
            primary_keys: Vec::new(),
            partition_key: None,
            commit_metadata: None,
            max_parallel_partitions: 2,
            prune_strategy: PruneStrategy::Probe,
            probe_concurrency: 8,
            max_parallel_files: 4,
            max_buffered_bytes: 64 * 1024 * 1024,
            max_fetch_bytes: DEFAULT_MAX_FETCH_BYTES,
            read_ahead_row_groups: false,
            commit_max_retries: 15,
            read_batch_size: 8192,
            target_file_size: None,
            isolate_source_rows: false,
            max_row_group_bytes: None,
            max_source_bytes: None,
            limits: ProcessLimits::global().clone(),
            probe_cache: Some(ProbeCache::global().clone()),
            order_columns: Vec::new(),
            pk_index: PkIndexMode::Off,
            pk_index_read_concurrency: 16,
            match_across_partitions: false,
        }
    }
}

/// Counters describing what one `upsert` did.
#[derive(Default, Debug, Clone)]
pub struct UpsertStats {
    /// The committed table version.
    pub version: i64,
    /// Distinct partitions the batch touched.
    pub partitions_touched: usize,
    /// Partitions rewritten only because they held a key of the batch, with no source
    /// row of their own (`match_across_partitions`). Part of `partitions_touched`.
    pub partitions_matched_only: usize,
    /// Existing files tombstoned (rewritten).
    pub files_removed: usize,
    /// New files written.
    pub files_added: usize,
    /// Live files proven match-free and left untouched.
    pub files_carried_over: usize,
    /// Files whose PK column(s) were actually read by the probe (prune_strategy=probe).
    pub files_probed: usize,
    /// Candidate files the probe decided from the probe cache, with no read.
    pub files_probe_cached: usize,
    /// Existing rows dropped in favour of an incoming row.
    pub rows_updated: usize,
    /// Incoming rows with no existing match.
    pub rows_inserted: usize,
    /// Incoming rows not written because the matched row has a newer order value (see
    /// [`UpsertOptions::order_columns`]).
    pub rows_older_than_main: usize,
    /// Unchanged rows rewritten into new files.
    pub rows_copied: usize,
    /// Rows in the (deduped) source batch.
    pub source_rows: usize,
    /// Source rows carrying a NULL PK component (always inserted, never matched).
    pub null_pk_rows: usize,
    /// Wall-clock ms spent planning: listing each partition's files and pruning which to rewrite.
    pub plan_ms: u64,
    /// Wall-clock ms spent rewriting the touched partitions (reading + probing targets, writing files).
    pub rewrite_ms: u64,
    /// Wall-clock ms the partition workers spent probing, summed over partitions (part of
    /// `rewrite_ms`, which runs partitions in parallel).
    pub probe_ms: u64,
    /// Wall-clock ms spent committing the new file set to the Delta log.
    pub commit_ms: u64,
    /// Non-nullable columns relaxed to nullable before this upsert because the table's
    /// data (or this batch) already contains nulls in them.
    pub columns_relaxed: usize,
    /// Wall-clock ms spent opening/refreshing the table snapshot around the upsert
    /// (initial refresh, conflict-retry refreshes, post-commit refresh). Set by
    /// [`crate::handle::TableHandle::upsert`]; 0 when the core `upsert` runs directly.
    pub open_ms: u64,
    /// Wall-clock ms of the full snapshot load that opened the handle. Reported on the
    /// first upsert through a [`crate::handle::TableHandle`] and 0 on every later one,
    /// so summing it over a handle's upserts gives the open cost exactly once; 0 when
    /// the core `upsert` runs directly.
    pub initial_open_ms: u64,
    /// Wall-clock ms spent importing the caller's source data into Arrow batches. Set
    /// by the language binding that owns the import; 0 when unset.
    pub ingest_ms: u64,
    /// Wall-clock ms spent deciding (and, rarely, performing) nullability relaxation
    /// before the upsert proper.
    pub relax_ms: u64,
    /// Wall-clock ms spent on post-commit checkpoint/log-cleanup maintenance. Non-zero
    /// only on checkpoint-boundary commits.
    pub maintenance_ms: u64,
    /// Candidate files a PK index entry said may hold a source key (rewritten unread in
    /// mode `On`, probed in `Shadow`).
    pub files_index_hit: usize,
    /// Candidate files a PK index entry proved key-free (carried over unread in `On`).
    pub files_index_skipped: usize,
    /// Candidate files neither the probe cache nor the index decided; they are probed.
    pub files_index_unknown: usize,
    /// Index segments read while planning.
    pub pk_index_segments_read: usize,
    /// Object-store requests of those reads.
    pub pk_index_requests: usize,
    pub pk_index_bytes_read: u64,
    /// Wall-clock ms of index planning (part of `plan_ms`).
    pub pk_index_read_ms: u64,
    /// Entries for files this upsert wrote, in its segment.
    pub pk_index_entries_written: usize,
    /// Entries for older files in its segment: learned by a probe that read every key,
    /// or copied from a segment whose last live file of the partition this upsert removes.
    pub pk_index_learned_entries: usize,
    pub pk_index_segment_bytes: usize,
    pub pk_index_write_ms: u64,
    /// The segment PUT failed; the commit went ahead without it.
    pub pk_index_write_failed: bool,
    /// Shadow mode: files the index said hold no source key, where the probe found one.
    /// Must stay 0.
    pub pk_index_shadow_false_negatives: usize,
    /// Shadow mode: index hits the probe did not confirm (hash collisions).
    pub pk_index_shadow_false_positives: usize,
    /// Why files were probed or written without an entry, by reason (the labels of
    /// `deltalite_pk_index_fallback_total`).
    pub pk_index_fallbacks: std::collections::BTreeMap<&'static str, usize>,
}

/// Per-table memo for the file-stats scan in [`columns_needing_relax`], which otherwise
/// JSON-parses every live Add action's stats on every upsert even though relaxation is
/// almost never needed. A column verified clean stays trusted while the table advances
/// only through this cache's own upserts: their source batches were verified null-free
/// for that column (or it would have been relaxed) and their rewrites only copy rows
/// out of verified-clean files. A commit this cache did not witness (a concurrent
/// writer, a delta-rs commit-retry interleave) leaves the table on a version the cache
/// never advanced to, so the next upsert rescans.
#[derive(Debug, Default)]
pub struct RelaxCache {
    /// Table version the clean set was verified against.
    version: Option<u64>,
    /// Non-nullable columns whose live files showed no positive evidence of nulls.
    clean: HashSet<String>,
}

impl RelaxCache {
    /// True when `column` was verified clean at `version`. Drops the memo first when it
    /// was verified against a different version.
    fn is_verified_clean(&mut self, version: u64, column: &str) -> bool {
        if self.version != Some(version) {
            self.version = None;
            self.clean.clear();
            return false;
        }
        self.clean.contains(column)
    }

    /// Record that `columns` showed no evidence of nulls in the table's files at
    /// `version`.
    fn record_clean(&mut self, version: u64, columns: impl IntoIterator<Item = String>) {
        if self.version != Some(version) {
            self.clean.clear();
        }
        self.version = Some(version);
        self.clean.extend(columns);
    }

    /// Carry the clean set forward onto the version this cache's own upsert just
    /// committed. Valid only when the commit landed directly on the verified version
    /// (`committed == verified + 1`): a bigger jump means another writer's actions are
    /// part of the new version, so the memo stays behind and the next upsert rescans.
    pub(crate) fn advance_own_commit(&mut self, committed: u64) {
        if self.version.is_some_and(|v| committed == v + 1) {
            self.version = Some(committed);
        }
    }
}

/// A file selected for rewrite, with the metadata needed to tombstone it.
pub(crate) struct TargetFile {
    pub(crate) path: String,
    pub(crate) size: u64,
    pub(crate) stats: Option<String>,
    pub(crate) remove: Remove,
    /// Footer the probe parsed, handed to the rewrite so a hit file is opened once. Lives
    /// only as long as this partition's rewrite: the reader task consumes it.
    pub(crate) metadata: Option<Arc<ParquetMetaData>>,
    /// `numRecords` of the Add stats, which a PK index entry must match.
    pub(crate) num_records: Option<u64>,
    /// What planning decided from the probe cache and the PK index.
    pub(crate) index: IndexDecision,
}

/// Which rows of one source batch belong to a partition. Chosen so the common shapes
/// are zero-copy: a batch wholly inside one partition is `All`, a partition-sorted
/// batch yields `Range`s (Arc-sharing slices), and only genuinely interleaved input
/// pays for a `take` copy -- and even then only inside the partition's worker, while
/// it runs, never all partitions at once.
#[derive(Debug)]
enum RowSel {
    /// Every row of the batch.
    All,
    /// A contiguous run of rows: `batch.slice(offset, len)`, zero-copy.
    Range { offset: usize, len: usize },
    /// Arbitrary row indices, materialised with `take` when the worker needs them.
    Indices(UInt32Array),
}

impl RowSel {
    /// `idx` must be strictly ascending (rows are scanned in order).
    fn from_indices(idx: Vec<u32>, batch_rows: usize) -> Self {
        if idx.len() == batch_rows {
            return RowSel::All;
        }
        match (idx.first(), idx.last()) {
            (Some(&first), Some(&last)) if idx.len() == (last - first) as usize + 1 => {
                // Ascending with span == count => consecutive.
                RowSel::Range {
                    offset: first as usize,
                    len: idx.len(),
                }
            }
            _ => RowSel::Indices(UInt32Array::from(idx)),
        }
    }

    fn len(&self, batch_rows: usize) -> usize {
        match self {
            RowSel::All => batch_rows,
            RowSel::Range { len, .. } => *len,
            RowSel::Indices(idx) => idx.len(),
        }
    }

    /// Materialise the selected rows of one column. `All`/`Range` are O(1) Arc clones.
    fn select_array(&self, col: &Arc<dyn Array>) -> Result<Arc<dyn Array>> {
        Ok(match self {
            RowSel::All => col.clone(),
            RowSel::Range { offset, len } => col.slice(*offset, *len),
            RowSel::Indices(idx) => take(col.as_ref(), idx, None)?,
        })
    }

    /// Materialise the selected rows of a whole batch. `All`/`Range` are O(1).
    fn select_batch(&self, batch: &RecordBatch) -> Result<RecordBatch> {
        Ok(match self {
            RowSel::All => batch.clone(),
            RowSel::Range { offset, len } => batch.slice(*offset, *len),
            RowSel::Indices(idx) => take_record_batch(batch, idx)?,
        })
    }
}

/// A partition's source rows, described by row selections into the shared cast batches
/// instead of a materialised slice. Holding this costs O(rows) u32 indices at worst and
/// nothing at best -- the data itself is materialised only inside the partition's
/// worker, bounded by `max_parallel_partitions`.
#[derive(Debug)]
struct PartitionSource {
    batches: Arc<Vec<RecordBatch>>,
    /// Selections for the batches that contribute rows, as (batch index, selection)
    /// in batch order. Sparse on purpose: a dense per-batch vector would make the
    /// planning structures O(distinct partitions x batches), which a highly chunked
    /// source with many partition values could blow up regardless of its Arrow size.
    sel: Vec<(usize, RowSel)>,
    /// Total selected rows across all batches.
    rows: usize,
}

impl PartitionSource {
    /// The contributing (batch, selection) pairs, in batch order.
    fn parts(&self) -> impl Iterator<Item = (&RecordBatch, &RowSel)> {
        self.sel.iter().map(|(bi, sel)| (&self.batches[*bi], sel))
    }

    /// The selected rows of one column (by table-schema index), per contributing
    /// batch. Narrow: used for PK columns only.
    fn select_column(&self, col_idx: usize) -> Result<Vec<Arc<dyn Array>>> {
        let mut out = Vec::new();
        for (b, sel) in self.parts() {
            if sel.len(b.num_rows()) == 0 {
                continue;
            }
            out.push(sel.select_array(b.column(col_idx))?);
        }
        Ok(out)
    }
}

struct PartitionWork {
    value: String,
    source: PartitionSource,
    rewrite: Vec<TargetFile>,
    carried: usize,
    /// The set of every source key, when the upsert matches across partitions.
    pkset: Option<Arc<PkSet>>,
}

struct PartitionOutcome {
    actions: Vec<Action>,
    files_added: usize,
    files_removed: usize,
    files_probed: usize,
    files_probe_cached: usize,
    probe_ms: u64,
    rows_updated: usize,
    rows_copied: usize,
    rows_inserted: usize,
    rows_older_than_main: usize,
    null_pk_rows: usize,
    carried: usize,
    /// Cache keys of the files this partition removes.
    removed_keys: Vec<String>,
    /// Key hashes of the files this partition wrote, stored once the commit lands.
    written_keys: Vec<(String, CollectedKeys)>,
    index: PartitionIndexOutcome,
}

/// A unit of byte budget: one permit from the per-call budget and one from the
/// process-global budget. Both ride with a batch from decode until the writer has
/// copied it into its buffer.
pub(crate) struct BudgetPermit {
    /// `None` only transiently inside `top_up`, while the estimate's permits have been
    /// released and the grown permits are being re-acquired.
    local: Option<OwnedSemaphorePermit>,
    global: Option<OwnedSemaphorePermit>,
    /// KiB currently held against the per-call budget (capped at its capacity).
    held_local_kb: u32,
    /// KiB currently held against the process-global budget (capped at its capacity).
    held_global_kb: u32,
}

/// Fetch-budget permits held by one reader from before its first data fetch until its
/// stream is dropped.
pub(crate) struct FetchPermit {
    _local: OwnedSemaphorePermit,
    _global: OwnedSemaphorePermit,
}

/// Per-call view of the budget semaphores plus their process-global counterparts.
#[derive(Clone)]
pub(crate) struct Budgets {
    local: Arc<Semaphore>,
    local_cap_kb: u32,
    fetch_local: Arc<Semaphore>,
    fetch_local_cap_kb: u32,
    limits: Arc<ProcessLimits>,
}

impl Budgets {
    pub(crate) fn new(
        max_buffered_bytes: usize,
        max_fetch_bytes: usize,
        limits: Arc<ProcessLimits>,
    ) -> Self {
        // KiB units: tokio's acquire_many takes u32.
        let local_cap_kb = (max_buffered_bytes / 1024).clamp(1, u32::MAX as usize) as u32;
        let fetch_local_cap_kb = (max_fetch_bytes / 1024).clamp(1, u32::MAX as usize) as u32;
        Self {
            local: Arc::new(Semaphore::new(local_cap_kb as usize)),
            local_cap_kb,
            fetch_local: Arc::new(Semaphore::new(fetch_local_cap_kb as usize)),
            fetch_local_cap_kb,
            limits,
        }
    }

    fn kb(bytes: usize) -> u64 {
        (bytes / 1024).max(1) as u64
    }

    /// Reserve fetch budget for `bytes` of compressed row-group data, capped at each
    /// budget's capacity so a row group larger than the whole budget still runs: it
    /// takes all of it and runs alone. Local before global, as everywhere.
    ///
    /// Deadlock freedom: a reader takes this once per file, before it holds any decode
    /// budget, and keeps it while it takes decode permits. Decode permits are released
    /// by the writer task, which never waits on the fetch budget, so every fetch holder
    /// can always finish and release.
    pub(crate) async fn acquire_fetch(&self, bytes: usize) -> Result<FetchPermit> {
        let want = Self::kb(bytes);
        let local_kb = want.min(self.fetch_local_cap_kb as u64) as u32;
        let global_kb = want.min(self.limits.fetch_cap_kb() as u64) as u32;
        // The per-call wait shares the process-wide bound, so a stuck holder of either
        // budget ends in an error that names the fetch budget.
        self.limits
            .bounded(Budget::Fetch, global_kb, async {
                let local = self
                    .fetch_local
                    .clone()
                    .acquire_many_owned(local_kb)
                    .await
                    .map_err(|_| Error::Generic("fetch-budget semaphore closed".into()))?;
                let global = self.limits.acquire_fetch_kb(global_kb).await?;
                Ok(FetchPermit {
                    _local: local,
                    _global: global,
                })
            })
            .await
    }

    /// Bytes of compressed row-group data one reader can hold without passing either
    /// fetch budget.
    pub(crate) fn fetch_cap_bytes(&self) -> usize {
        self.fetch_local_cap_kb.min(self.limits.fetch_cap_kb()) as usize * 1024
    }

    /// Acquire byte budget for `bytes`, capped at both budgets' capacities so a batch
    /// larger than either budget still makes progress. Local before global, the fixed
    /// order used everywhere (see `crate::limits` module docs).
    pub(crate) async fn acquire_bytes(&self, bytes: usize) -> Result<BudgetPermit> {
        let want = Self::kb(bytes);
        let local_kb = want.min(self.local_cap_kb as u64) as u32;
        let global_kb = want.min(self.limits.buffer_cap_kb() as u64) as u32;
        let (local, global) = self.acquire_byte_pair(local_kb, global_kb).await?;
        Ok(BudgetPermit {
            local: Some(local),
            global: Some(global),
            held_local_kb: local_kb,
            held_global_kb: global_kb,
        })
    }

    /// Local before global, the fixed order used everywhere (see `crate::limits`). The
    /// per-call wait shares the process-wide bound, so a stuck holder of either budget
    /// ends in an error that names the buffer budget.
    async fn acquire_byte_pair(
        &self,
        local_kb: u32,
        global_kb: u32,
    ) -> Result<(OwnedSemaphorePermit, OwnedSemaphorePermit)> {
        self.limits
            .bounded(Budget::Buffer, global_kb, async {
                let local = self
                    .local
                    .clone()
                    .acquire_many_owned(local_kb)
                    .await
                    .map_err(|_| Error::Generic("byte-budget semaphore closed".into()))?;
                let global = self.limits.acquire_buffer_kb(global_kb).await?;
                Ok((local, global))
            })
            .await
    }

    /// Grow `permit` so it covers `total_bytes` (used after a decode turns out larger
    /// than the pre-decode estimate). Total held stays capped at each budget's capacity,
    /// preserving the oversized-batch progress guarantee; a decode smaller than the
    /// estimate keeps the estimate's permits, which only errs conservative.
    ///
    /// Growth *releases the estimate's permits before re-acquiring the larger amount*
    /// rather than acquiring the extra while still holding them. Acquiring-while-holding
    /// wedges the worker: concurrent readers that each reserved an estimate and then block
    /// for more form a hold-and-wait cycle -- their estimates can pin the whole budget with
    /// no holder able to release. Releasing first means a reader never waits on the budget
    /// while holding any of it, so some waiter can always make progress. The decoded batch
    /// stays resident during the brief re-acquire gap, but it is already allocated and the
    /// wait is bounded by the budget draining as writers flush.
    pub(crate) async fn top_up(&self, permit: &mut BudgetPermit, total_bytes: usize) -> Result<()> {
        let want = Self::kb(total_bytes);
        let want_local = want.min(self.local_cap_kb as u64) as u32;
        let want_global = want.min(self.limits.buffer_cap_kb() as u64) as u32;
        if want_local <= permit.held_local_kb && want_global <= permit.held_global_kb {
            return Ok(());
        }
        // Release both budgets before re-acquiring either, so no growth ever waits while
        // holding budget (holding one semaphore while waiting on the other would deadlock
        // just as surely as holding an estimate while waiting to grow it).
        permit.local = None;
        permit.global = None;
        permit.held_local_kb = 0;
        permit.held_global_kb = 0;
        let (local, global) = self.acquire_byte_pair(want_local, want_global).await?;
        permit.local = Some(local);
        permit.global = Some(global);
        permit.held_local_kb = want_local;
        permit.held_global_kb = want_global;
        Ok(())
    }
}

/// Run one streaming partition upsert against `table` and commit the result.
///
/// This is the replacement for `DeltaTable.merge(...).when_matched_update_all()
/// .when_not_matched_insert_all().execute()`: identity is `(primary_keys, partition)`,
/// matched target rows are replaced wholesale by the source row, unmatched source rows
/// insert, unmatched target rows survive verbatim, and SQL NULL semantics apply to the
/// primary keys (a NULL component never matches). The whole batch lands in ONE commit
/// carrying `opts.commit_metadata` in flat `commitInfo`.
pub async fn upsert(
    table: &DeltaTable,
    source_batches: Vec<RecordBatch>,
    source_schema: SchemaRef,
    opts: UpsertOptions,
) -> Result<UpsertStats> {
    upsert_cached(
        table,
        source_batches,
        source_schema,
        opts,
        &mut RelaxCache::default(),
    )
    .await
}

/// [`upsert`] with a caller-held [`RelaxCache`], so repeated upserts through one handle
/// skip the per-file relax scan when the table has only advanced through their own
/// commits.
#[instrument(
    level = "info",
    skip_all,
    fields(
        prune_strategy = opts.prune_strategy.as_str(),
        source_rows = tracing::field::Empty,
        partitions = tracing::field::Empty,
        version = tracing::field::Empty,
    )
)]
pub async fn upsert_cached(
    table: &DeltaTable,
    source_batches: Vec<RecordBatch>,
    source_schema: SchemaRef,
    opts: UpsertOptions,
    relax_cache: &mut RelaxCache,
) -> Result<UpsertStats> {
    upsert_cached_with_state(table, source_batches, source_schema, opts, relax_cache)
        .await
        .map(|(stats, _)| stats)
}

/// [`upsert_cached`] that also returns the table state delta-rs derived for the commit
/// it wrote (what every delta-rs operation returns as its resulting table), so a
/// long-lived handle can adopt it instead of reading the log again. When delta-rs had to
/// retry the commit behind another writer, the state includes that writer's commit.
pub async fn upsert_cached_with_state(
    table: &DeltaTable,
    source_batches: Vec<RecordBatch>,
    source_schema: SchemaRef,
    opts: UpsertOptions,
    relax_cache: &mut RelaxCache,
) -> Result<(UpsertStats, DeltaTableState)> {
    let started = Instant::now();
    let strategy = opts.prune_strategy.as_str();
    let result = upsert_with_relax(table, source_batches, source_schema, opts, relax_cache).await;

    // Static label values only -- no per-call allocation (rust/CLAUDE.md).
    histogram!("deltalite_upsert_duration_seconds").record(started.elapsed().as_secs_f64());
    match &result {
        Ok((stats, _)) => {
            counter!("deltalite_upserts_total", "outcome" => "ok", "prune_strategy" => strategy)
                .increment(1);
            counter!("deltalite_files_added_total").increment(stats.files_added as u64);
            counter!("deltalite_files_removed_total").increment(stats.files_removed as u64);
            counter!("deltalite_files_carried_over_total")
                .increment(stats.files_carried_over as u64);
            counter!("deltalite_files_probed_total").increment(stats.files_probed as u64);
            counter!("deltalite_files_probe_cached_total")
                .increment(stats.files_probe_cached as u64);
            counter!("deltalite_rows_updated_total").increment(stats.rows_updated as u64);
            counter!("deltalite_rows_inserted_total").increment(stats.rows_inserted as u64);
            counter!("deltalite_rows_copied_total").increment(stats.rows_copied as u64);
        }
        Err(e) => {
            counter!(
                "deltalite_upserts_total",
                "outcome" => "error",
                "prune_strategy" => strategy,
                "error_kind" => e.kind()
            )
            .increment(1);
        }
    }
    result
}

/// Relax lying non-nullable columns before the upsert proper.
///
/// A table can declare a column non-nullable while its files already hold nulls in it:
/// the delta-rs MERGE writes such rows without complaint, so tables that ever took that
/// path are permanently poisoned for deltalite, whose partition rewrite re-reads those
/// files and fails Arrow's nullability validation on every subsequent upsert. Flipping
/// the column to nullable in the table metadata is protocol-legal, matches the state a
/// reset-and-resync would produce, and is the only honest description of the data that
/// is already there. The same applies to a batch that carries (or null-pads) nulls in a
/// non-nullable column: without the relax the write fails; with the fallback it writes
/// nulls under a schema that denies them.
async fn upsert_with_relax(
    table: &DeltaTable,
    source_batches: Vec<RecordBatch>,
    source_schema: SchemaRef,
    opts: UpsertOptions,
    relax_cache: &mut RelaxCache,
) -> Result<(UpsertStats, DeltaTableState)> {
    // Before the relax, so a refused batch never makes a metadata commit.
    let table_schema = RecordBatchWriter::for_table(table)?.arrow_schema();
    check_order_columns(&source_batches, &source_schema, &table_schema, &opts)?;
    cross::check_options(&opts, table.snapshot()?.metadata().partition_columns())?;
    let relax_started = Instant::now();
    let relax = columns_needing_relax(table, &source_batches, &source_schema, relax_cache).await?;
    if relax.is_empty() {
        let relax_ms = relax_started.elapsed().as_millis() as u64;
        let (mut stats, state) = upsert_inner(table, source_batches, source_schema, opts).await?;
        stats.relax_ms = relax_ms;
        // Our own commit added no nulls to the verified-clean columns (the source was
        // checked above; existing rows only move between files), so the memo may follow
        // it. `advance_own_commit` refuses any commit that did not land directly on the
        // verified version, which is what protects against interleaved writers.
        if let Ok(committed) = u64::try_from(stats.version) {
            relax_cache.advance_own_commit(committed);
        }
        return Ok((stats, state));
    }

    relax_columns_to_nullable(table, &relax).await?;
    // Re-read the log so the writer (and every schema derived from the table) observes
    // the relaxed metadata; the borrowed handle still sees the old snapshot. The state
    // the upsert's commit then yields sits on top of the relax commit, so it is complete.
    let mut fresh = table.clone();
    fresh.update_incremental(None).await?;
    let relax_ms = relax_started.elapsed().as_millis() as u64;
    let (mut stats, state) = upsert_inner(&fresh, source_batches, source_schema, opts).await?;
    stats.columns_relaxed = relax.len();
    stats.relax_ms = relax_ms;
    Ok((stats, state))
}

/// Non-nullable table columns that verifiably contain nulls -- in the incoming batch
/// (present with nulls, or absent so the cast will null-pad it) or in the table's own
/// files (Add-action `nullCount` stats). Only positive evidence relaxes: files without
/// stats are left alone, so a clean table's schema is never touched.
pub(crate) async fn columns_needing_relax(
    table: &DeltaTable,
    source_batches: &[RecordBatch],
    source_schema: &Schema,
    cache: &mut RelaxCache,
) -> Result<Vec<String>> {
    let snapshot = table.snapshot()?;
    let non_nullable: Vec<String> = snapshot
        .schema()
        .fields()
        .filter(|f| !f.nullable)
        .map(|f| f.name().to_string())
        .collect();
    if non_nullable.is_empty() {
        return Ok(vec![]);
    }

    // The source-side check always runs -- it is O(columns) and each batch is new
    // evidence. Only the file-stats scan below is memoized.
    let version = snapshot.version();
    let mut relax: Vec<String> = Vec::new();
    let mut unresolved: Vec<String> = Vec::new();
    for name in non_nullable {
        match source_schema.index_of(&name) {
            Err(_) => relax.push(name),
            Ok(idx) => {
                if source_batches
                    .iter()
                    .any(|b| b.column(idx).null_count() > 0)
                {
                    relax.push(name);
                } else if !cache.is_verified_clean(version, &name) {
                    unresolved.push(name);
                }
            }
        }
    }

    if !unresolved.is_empty() {
        let views: Vec<_> = table
            .get_active_add_actions_by_partitions(&[])
            .try_collect()
            .await?;
        'files: for v in views {
            let Some(stats) = v.stats() else { continue };
            let Ok(parsed) = serde_json::from_str::<Value>(&stats) else {
                continue;
            };
            let Some(nulls) = parsed.get("nullCount") else {
                continue;
            };
            let mut i = 0;
            while i < unresolved.len() {
                if nulls
                    .get(&unresolved[i])
                    .and_then(Value::as_i64)
                    .unwrap_or(0)
                    > 0
                {
                    relax.push(unresolved.swap_remove(i));
                    if unresolved.is_empty() {
                        break 'files;
                    }
                } else {
                    i += 1;
                }
            }
        }
        // Whatever survived the scan showed no evidence of nulls at this version; the
        // next upsert through the same cache skips scanning these columns.
        cache.record_clean(version, unresolved);
    }

    relax.sort();
    Ok(relax)
}

/// Commit a metadata action flipping `columns` to nullable. Runs as its own commit so
/// the upsert that follows plans against the relaxed schema; concurrent writers see a
/// MetadataChanged conflict and re-plan (or fall back), exactly as for any other
/// schema evolution.
pub(crate) async fn relax_columns_to_nullable(
    table: &DeltaTable,
    columns: &[String],
) -> Result<()> {
    let snapshot = table.snapshot()?;
    let schema = snapshot.schema();
    let relaxed = StructType::try_new(schema.fields().map(|f| {
        let mut field = f.clone();
        if columns.iter().any(|c| c == f.name()) {
            field.nullable = true;
        }
        field
    }))
    .map_err(|e| Error::Generic(format!("cannot build relaxed schema: {e}")))?;

    let metadata = snapshot
        .metadata()
        .clone()
        .with_schema(&relaxed)
        .map_err(|e| Error::Generic(format!("cannot update table metadata: {e}")))?;
    let operation = DeltaOperation::UpdateFieldMetadata {
        fields: relaxed.fields().cloned().collect(),
    };

    CommitBuilder::from(
        CommitProperties::default()
            .with_create_checkpoint(false)
            .with_cleanup_expired_logs(Some(false)),
    )
    .with_actions(vec![metadata.into()])
    .build(Some(snapshot), table.log_store(), operation)
    .await?;

    info!(
        columns = ?columns,
        "relaxed non-nullable columns that already contain nulls to nullable"
    );
    counter!("deltalite_columns_relaxed_total").increment(columns.len() as u64);
    Ok(())
}

async fn upsert_inner(
    table: &DeltaTable,
    mut source_batches: Vec<RecordBatch>,
    source_schema: SchemaRef,
    opts: UpsertOptions,
) -> Result<(UpsertStats, DeltaTableState)> {
    if opts.primary_keys.is_empty() {
        return Err(Error::Generic(
            "primary_keys must not be empty for an upsert".into(),
        ));
    }

    let snapshot = table.snapshot()?;
    ensure_supported_table(table)?;

    // Explicit argument wins; otherwise honour the table's own `delta.targetFileSize`,
    // exactly as delta-rs's own operations do.
    let effective_target_file_size = resolve_target_file_size(
        opts.target_file_size,
        snapshot.table_config().target_file_size().get() as usize,
    );

    // Take the arrow schema from a writer built for this table: it is by construction
    // exactly the schema the writer will expect on the way back in, so casting to it
    // cannot drift from what `RecordBatchWriter` accepts.
    let table_schema: SchemaRef = RecordBatchWriter::for_table(table)?.arrow_schema();

    let extra = unknown_columns(&source_schema, &table_schema);
    if !extra.is_empty() {
        return Err(Error::SchemaMismatch(format!(
            "source has columns not present in the table schema: {extra:?}. \
             Additive schema evolution must run before upsert."
        )));
    }

    // The table's own metadata is the source of truth for partitioning, not the caller's
    // hint: a table created unpartitioned must be treated as unpartitioned even if a
    // partition_key is passed (this mirrors the helper's partition-downgrade check).
    let partition_columns: Vec<String> = snapshot.metadata().partition_columns().to_vec();
    if partition_columns.len() > 1 {
        return Err(Error::Unsupported(format!(
            "deltalite supports at most one partition column, table has {partition_columns:?}"
        )));
    }
    let partition_col: Option<String> = partition_columns.first().cloned();
    if let (Some(tbl), Some(req)) = (&partition_col, &opts.partition_key) {
        if tbl != req {
            return Err(Error::Generic(format!(
                "table is partitioned by '{tbl}' but upsert was called with partition_key '{req}'"
            )));
        }
    }

    // --- Ingest: cast each source batch to the table schema, and stop there. ---------
    //
    // The source is the one memory term that scales with caller-supplied size rather
    // than being bounded by a knob, so it is held exactly once. The batches are never
    // concatenated and never split eagerly: partition membership is planned as row
    // selections (`RowSel`, O(rows) u32 indices at worst), and each partition's worker
    // materialises its own rows only when it runs. The previous concat-then-split form
    // held the concatenated batch and every partition's slice simultaneously --
    // measured at ~3x the source; now at most `max_parallel_partitions` slices exist
    // at any moment on top of the single shared copy.
    let mut cast: Vec<RecordBatch> = Vec::with_capacity(source_batches.len());
    for b in source_batches.drain(..) {
        // `b` is dropped each iteration; when no cast is needed `cast_to_schema`
        // returns Arc-shared columns, so this does not duplicate buffers.
        cast.push(cast_to_schema(&b, &table_schema)?);
    }
    let source_rows: usize = cast.iter().map(RecordBatch::num_rows).sum();

    // --- Source-size guard: fail at the front door, not as an OOM mid-rewrite. -------
    let mut footprint = source_footprint(
        &cast,
        &table_schema,
        &opts.primary_keys,
        &opts.order_columns,
    )?;
    let hash_copies =
        usize::from(opts.pk_index.reads()) + usize::from(opts.match_across_partitions);
    footprint.pk_set_bytes = footprint
        .pk_set_bytes
        .saturating_add(estimate_hash_copy_bytes(source_rows, hash_copies));
    check_source_size(&footprint, resolve_max_source_bytes(opts.max_source_bytes))?;

    let batches = Arc::new(cast);
    let groups = plan_partition_sources(&batches, partition_col.as_deref())?;

    tracing::Span::current().record("source_rows", source_rows);
    tracing::Span::current().record("partitions", groups.len());
    debug!(
        source_rows,
        source_bytes = footprint.source_bytes,
        partitions = groups.len(),
        target_file_size = effective_target_file_size,
        "planned partition groups"
    );

    // Index of the first PK column in the table schema, for stats-based pruning.
    let pk0_idx = table_schema.index_of(&opts.primary_keys[0]).ok();
    let cross_applies = cross::applies(&opts, partition_col.as_deref());
    let mut cross = if cross_applies {
        Some(CrossPartition::build(
            &batches,
            &table_schema,
            &opts.primary_keys,
            pk0_idx,
        )?)
    } else {
        None
    };
    // `None` unless the call asked for the PK index and the PK types have a stable hash.
    let index = if opts.pk_index.writes() {
        pk_types(&table_schema, &opts.primary_keys)
            .ok()
            .and_then(|t| {
                UpsertIndex::new(
                    opts.pk_index,
                    &opts.primary_keys,
                    &t,
                    partition_col.as_deref(),
                )
            })
    } else {
        None
    };
    let index_reads = index
        .as_ref()
        .is_some_and(|i| i.reads() && opts.prune_strategy == PruneStrategy::Probe);
    // Per-call budgets; the process-global ones in `opts.limits` apply on top.
    let budgets = Budgets::new(
        opts.max_buffered_bytes,
        opts.max_fetch_bytes,
        opts.limits.clone(),
    );

    let plan_started = Instant::now();
    let values: Vec<&str> = groups.iter().map(|(v, _)| v.as_str()).collect();
    let files_by_group = list_files_by_partition(table, partition_col.as_deref(), &values).await?;
    let mut planned: Vec<(String, PartitionSource, Vec<TargetFile>)> = groups
        .into_iter()
        .zip(files_by_group)
        .map(|((value, source), files)| (value, source, files))
        .collect();
    if let (Some(cross), Some(col)) = (&mut cross, partition_col.as_deref()) {
        cross
            .add_other_partitions(table, col, &mut planned, &opts)
            .await?;
    }
    let mut work = Vec::with_capacity(planned.len());
    let mut live_segments: Vec<Vec<(SegmentId, usize)>> = Vec::new();
    for (value, source, files) in planned {
        if index_reads {
            live_segments.push(segments_of(&files));
        }
        // Stats-based pruning is free (the Add-action stats are already in memory), so
        // both `Stats` and `Probe` apply it; `Probe` then verifies the survivors by
        // reading their PK columns inside the partition worker.
        let (rewrite, carried) = match opts.prune_strategy {
            PruneStrategy::None => (files, 0usize),
            PruneStrategy::Stats | PruneStrategy::Probe => {
                let src_range = match (&cross, pk0_idx) {
                    (Some(cross), _) => cross.source_range.clone(),
                    (None, Some(idx)) => source_pk_range(&source, idx)?,
                    (None, None) => None,
                };
                prune_by_pk_stats(files, src_range.as_ref(), &opts.primary_keys)
            }
        };
        work.push(PartitionWork {
            value,
            source,
            rewrite,
            carried,
            pkset: cross.as_ref().map(|c| c.pkset.clone()),
        });
    }

    let index_read = match (&index, index_reads) {
        (Some(ix), true) => Some(
            resolve_with_index(
                table,
                ix,
                &mut work,
                live_segments,
                &table_schema,
                &opts,
                &budgets,
            )
            .await?,
        ),
        _ => None,
    };

    if let Some(cross) = &mut cross {
        cross.drop_settled(&mut work, opts.pk_index == PkIndexMode::On);
    }

    let plan_ms = plan_started.elapsed().as_millis() as u64;

    // --- Rewrite (parallel across partitions) ----------------------------------------
    let rewrite_started = Instant::now();
    let partitions_touched = work.len();
    let semaphore = Arc::new(Semaphore::new(opts.max_parallel_partitions.max(1)));
    let opts = Arc::new(opts);
    let mut handles = Vec::new();

    for w in work {
        // Fixed acquisition order everywhere: local partition permit, then the
        // process-global one. Consistent ordering is what makes the two semaphore
        // layers deadlock-free against each other.
        let local_permit = semaphore
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| Error::Generic("partition semaphore closed".into()))?;
        let global_permit = opts.limits.acquire_partition().await?;
        let table = table.clone();
        let schema = table_schema.clone();
        let opts = opts.clone();
        let pcol = partition_col.clone();
        let budgets = budgets.clone();
        let index = index.clone();
        let match_only = w.source.rows == 0;
        let handle = tokio::spawn(async move {
            let r = rewrite_partition(
                &table,
                w,
                schema,
                pcol,
                &opts,
                budgets,
                effective_target_file_size,
                index,
            )
            .await;
            drop(local_permit);
            drop(global_permit);
            r
        });
        handles.push((match_only, handle));
    }

    let mut stats = UpsertStats {
        partitions_touched,
        source_rows,
        ..Default::default()
    };
    let mut actions: Vec<Action> = Vec::new();
    let mut removed_keys: Vec<String> = Vec::new();
    let mut written_keys: Vec<(String, CollectedKeys)> = Vec::new();
    let mut index_entries: Vec<IndexedEntry> = Vec::new();
    let mut removed_paths: Vec<String> = Vec::new();
    let carry = index_read.map(|(read, carry)| {
        apply_index_read(&mut stats, read);
        carry
    });

    for (match_only, h) in handles {
        let outcome = h
            .await
            .map_err(|e| Error::Generic(format!("partition worker panicked: {e}")))??;
        if match_only && outcome.files_removed > 0 {
            stats.partitions_matched_only += 1;
        }
        stats.files_added += outcome.files_added;
        stats.files_removed += outcome.files_removed;
        stats.files_probed += outcome.files_probed;
        stats.files_probe_cached += outcome.files_probe_cached;
        stats.probe_ms += outcome.probe_ms;
        stats.files_carried_over += outcome.carried;
        stats.rows_updated += outcome.rows_updated;
        stats.rows_copied += outcome.rows_copied;
        stats.rows_inserted += outcome.rows_inserted;
        stats.rows_older_than_main += outcome.rows_older_than_main;
        stats.null_pk_rows += outcome.null_pk_rows;
        actions.extend(outcome.actions);
        removed_keys.extend(outcome.removed_keys);
        written_keys.extend(outcome.written_keys);
        let ix = outcome.index;
        stats.pk_index_shadow_false_negatives += ix.shadow_false_negatives;
        stats.pk_index_shadow_false_positives += ix.shadow_false_positives;
        ix.fallbacks.merge_into(&mut stats.pk_index_fallbacks);
        index_entries.extend(ix.entries);
        removed_paths.extend(ix.removed);
    }
    if let Some(cross) = &cross {
        cross.finish(&mut stats);
    }

    let rewrite_ms = rewrite_started.elapsed().as_millis() as u64;

    // Every row was older than its stored row, so the rewritten files hold what the live
    // ones hold: drop them instead of committing a rewrite that changes nothing.
    if !opts.order_columns.is_empty() && stats.rows_updated + stats.rows_inserted == 0 {
        delete_uncommitted(table, &actions).await;
        stats.files_added = 0;
        stats.files_removed = 0;
        stats.plan_ms = plan_ms;
        stats.rewrite_ms = rewrite_ms;
        stats.version = snapshot.version() as i64;
        return Ok((stats, snapshot.clone()));
    }

    // --- Index segment: written before the commit, never failing it ----------------
    let segment = match &index {
        Some(ix) => {
            if let Some(carry) = carry {
                index_entries.extend(carried_entries(ix, carry, &removed_paths, &actions));
            }
            Some(write_index_segment(table, ix, index_entries, &mut stats).await)
        }
        None => None,
    };

    // --- Commit ----------------------------------------------------------------------
    // A cross-partition upsert read the whole table, so it checks concurrent commits
    // itself (see `cross::commit`); the others rely on delta-rs's retry and conflict check.
    let committed = match &cross {
        Some(cross) => {
            cross::commit(
                table,
                snapshot,
                actions,
                &partition_columns,
                &opts,
                &cross.pkset,
                cross.source_range.as_ref(),
                &table_schema,
                &budgets,
            )
            .await?
        }
        None => {
            commit_partition_overwrite(
                table,
                snapshot,
                actions,
                &partition_columns,
                opts.commit_max_retries,
                opts.commit_metadata.clone(),
            )
            .await?
        }
    };

    // Only a landed commit makes the written files live and the removed files dead. Before
    // it, a written file may be an orphan that no snapshot ever names.
    if let Some(cache) = &opts.probe_cache {
        cache.remove_all(removed_keys.iter().map(String::as_str));
        let signature = pk_signature(&table_schema, &opts.primary_keys, &partition_col)?;
        for (key, keys) in written_keys {
            keys.store(cache, key, signature);
        }
        if let (Some(segment), PruneStrategy::Probe) = (segment, opts.prune_strategy) {
            let trust_index = opts.pk_index == PkIndexMode::On;
            segment.store_in_cache(cache, table.table_url().as_str(), signature, trust_index);
        }
    }

    stats.plan_ms = plan_ms;
    stats.rewrite_ms = rewrite_ms;
    stats.commit_ms = committed.commit_ms;
    stats.maintenance_ms = committed.maintenance_ms;
    stats.version = committed.version;
    tracing::Span::current().record("version", stats.version);
    info!(
        version = stats.version,
        partitions = stats.partitions_touched,
        files_added = stats.files_added,
        files_removed = stats.files_removed,
        files_carried_over = stats.files_carried_over,
        rows_updated = stats.rows_updated,
        rows_inserted = stats.rows_inserted,
        rows_copied = stats.rows_copied,
        plan_ms = stats.plan_ms,
        rewrite_ms = stats.rewrite_ms,
        commit_ms = stats.commit_ms,
        "upsert committed"
    );
    Ok((stats, committed.state))
}

/// Segments named by `files` (UUIDv8 names), each once, with how many files name it.
fn segments_of(files: &[TargetFile]) -> Vec<(SegmentId, usize)> {
    let mut named: Vec<SegmentId> = files
        .iter()
        .filter_map(|f| parse_data_file(&f.path).map(|(s, _)| s))
        .collect();
    named.sort_unstable();
    let mut out: Vec<(SegmentId, usize)> = Vec::new();
    for s in named {
        match out.last_mut() {
            Some((last, n)) if *last == s => *n += 1,
            _ => out.push((s, 1)),
        }
    }
    out
}

/// Decide the candidate files of `work` from the probe cache and the PK index before the
/// partition workers run (see [`crate::pkindex::resolve`]), and record the decisions on
/// the files.
async fn resolve_with_index(
    table: &DeltaTable,
    index: &UpsertIndex,
    work: &mut [PartitionWork],
    live_segments: Vec<Vec<(SegmentId, usize)>>,
    table_schema: &SchemaRef,
    opts: &UpsertOptions,
    budgets: &Budgets,
) -> Result<(ReadStats, Carry)> {
    let hasher = KeyHasher::new(&pk_types(table_schema, &opts.primary_keys)?)?;
    let mut pk_idx = Vec::with_capacity(opts.primary_keys.len());
    for pk in &opts.primary_keys {
        pk_idx.push(table_schema.index_of(pk)?);
    }
    let mut plans = Vec::with_capacity(work.len());
    for (w, live_segments) in work.iter().zip(live_segments) {
        // A set shared across partitions sorts its hashes once for all of them.
        let source_hashes = match &w.pkset {
            Some(pkset) => pkset.sorted_key_hashes().ok_or_else(|| {
                Error::Generic("index planning on a PK set built without hashes".into())
            })?,
            None => partition_source_hashes(&w.source, &hasher, &pk_idx)?,
        };
        let candidates = w
            .rewrite
            .iter()
            .map(|f| CandidateFile {
                path: &f.path,
                size: f.size,
                num_records: f.num_records,
                partition: index.partition_of(f.remove.partition_values.as_ref()),
            })
            .collect();
        plans.push(PartitionPlan {
            source_hashes,
            candidates,
            live_segments,
        });
    }
    let store = table.object_store();
    let table_url = table.table_url().as_str().to_string();
    let cache = opts
        .probe_cache
        .as_deref()
        .filter(|c| c.enabled())
        .map(|cache| CacheLookup {
            cache,
            table_url: &table_url,
            signature: index.signature,
        });
    let (decisions, stats, carry) = resolve(
        &store,
        index,
        &plans,
        cache,
        budgets,
        opts.pk_index_read_concurrency,
    )
    .await;
    drop(plans);
    for (w, decisions) in work.iter_mut().zip(decisions) {
        for (f, d) in w.rewrite.iter_mut().zip(decisions) {
            f.index = d;
        }
    }
    Ok((stats, carry))
}

/// The sorted hashes of the matchable keys of `source`, selected as `rewrite_partition`
/// selects them for its PkSet; rows with a NULL component are not hashed.
fn partition_source_hashes(
    source: &PartitionSource,
    hasher: &KeyHasher,
    pk_idx: &[usize],
) -> Result<Arc<[u64]>> {
    let mut hashes = Vec::with_capacity(source.rows);
    for (b, sel) in source.parts() {
        let n = sel.len(b.num_rows());
        if n == 0 {
            continue;
        }
        let cols = pk_idx
            .iter()
            .map(|&ci| sel.select_array(b.column(ci)))
            .collect::<Result<Vec<_>>>()?;
        hasher.hash_columns(&cols, n, &mut hashes)?;
    }
    hashes.sort_unstable();
    hashes.dedup();
    Ok(hashes.into())
}

/// The entries `carry` copies into this attempt's segment, given the files the workers
/// remove and the files `actions` add (see [`Carry::into_entries`]).
fn carried_entries(
    index: &UpsertIndex,
    carry: Carry,
    removed_paths: &[String],
    actions: &[Action],
) -> Vec<IndexedEntry> {
    let segment = index.file_ids.segment();
    let named: HashSet<Partition> = actions
        .iter()
        .filter_map(|a| match a {
            Action::Add(add) => Some(add),
            _ => None,
        })
        .filter(|add| parse_data_file(&add.path).is_some_and(|(s, _)| s == segment))
        .map(|add| partition_of(&add.partition_values, index.partition_col.as_deref()))
        .collect();
    let removed: HashSet<&str> = removed_paths.iter().map(String::as_str).collect();
    carry.into_entries(&removed, &named)
}

fn apply_index_read(stats: &mut UpsertStats, read: ReadStats) {
    stats.files_index_hit += read.index_hits;
    stats.files_index_skipped += read.index_misses;
    stats.files_index_unknown += read.unknown;
    stats.pk_index_segments_read += read.segments_read;
    stats.pk_index_requests += read.requests;
    stats.pk_index_bytes_read += read.bytes_read;
    stats.pk_index_read_ms += read.read_ms;
    read.fallbacks.merge_into(&mut stats.pk_index_fallbacks);
}

/// Build this attempt's segment from the workers' entries and PUT it. A failed PUT is
/// recorded in `stats` and does not stop the commit.
async fn write_index_segment(
    table: &DeltaTable,
    index: &UpsertIndex,
    entries: Vec<IndexedEntry>,
    stats: &mut UpsertStats,
) -> SegmentAssembly {
    let mut segment = SegmentAssembly::new(index);
    let mut fallbacks = Fallbacks::default();
    for e in entries {
        segment.add(e, &mut fallbacks);
    }
    fallbacks.merge_into(&mut stats.pk_index_fallbacks);
    let written = segment.put(&table.object_store()).await;
    stats.pk_index_entries_written = written.entries_written;
    stats.pk_index_learned_entries = written.learned_entries;
    stats.pk_index_segment_bytes = written.bytes;
    stats.pk_index_write_ms = written.write_ms;
    stats.pk_index_write_failed = written.failed;
    segment
}

/// Best-effort delete of the files `actions` added, which no commit references.
async fn delete_uncommitted(table: &DeltaTable, actions: &[Action]) {
    let store = table.object_store();
    for action in actions {
        let Action::Add(add) = action else { continue };
        let Ok(path) = Path::from_url_path(&add.path) else {
            continue;
        };
        if let Err(e) = object_store::ObjectStoreExt::delete(&store, &path).await {
            warn!(path = %add.path, error = %e, "could not delete an uncommitted file");
        }
    }
}

fn check_order_columns(
    source_batches: &[RecordBatch],
    source_schema: &SchemaRef,
    table_schema: &SchemaRef,
    opts: &UpsertOptions,
) -> Result<()> {
    for column in &opts.order_columns {
        if table_schema.index_of(column).is_err() {
            return Err(Error::SchemaMismatch(format!(
                "order column '{column}' not found in table schema"
            )));
        }
        let idx = source_schema.index_of(column).map_err(|_| {
            Error::SchemaMismatch(format!(
                "order column '{column}' is missing from the source"
            ))
        })?;
        let nulls: usize = source_batches
            .iter()
            .map(|b| b.column(idx).logical_null_count())
            .sum();
        if nulls > 0 {
            return Err(Error::Generic(format!(
                "order column '{column}' holds {nulls} null value(s); a guarded upsert needs one \
                 on every row"
            )));
        }
    }
    Ok(())
}

/// The order value of every keyed source row of one partition, for the guard in
/// [`UpsertOptions::order_columns`]. Keys and orders are arrow-row encoded with the table's
/// types, so stored rows compare as bytes.
struct OrderGuard {
    key_converter: RowConverter,
    order_converter: RowConverter,
    pk_idx: Vec<usize>,
    order_idx: Vec<usize>,
    source: HashMap<Box<[u8]>, SourceOrder>,
}

struct SourceOrder {
    order: Box<[u8]>,
    position: u32,
}

impl OrderGuard {
    fn build(
        source: &PartitionSource,
        table_schema: &SchemaRef,
        opts: &UpsertOptions,
    ) -> Result<Option<Self>> {
        if opts.order_columns.is_empty() {
            return Ok(None);
        }
        let index = |name: &String| {
            table_schema
                .index_of(name)
                .map_err(|_| Error::SchemaMismatch(format!("column '{name}' not in table schema")))
        };
        let pk_idx = opts
            .primary_keys
            .iter()
            .map(index)
            .collect::<Result<Vec<_>>>()?;
        let order_idx = opts
            .order_columns
            .iter()
            .map(index)
            .collect::<Result<Vec<_>>>()?;
        let converter = |idx: &[usize]| {
            RowConverter::new(
                idx.iter()
                    .map(|i| SortField::new(table_schema.field(*i).data_type().clone()))
                    .collect(),
            )
        };
        let mut guard = Self {
            key_converter: converter(&pk_idx)?,
            order_converter: converter(&order_idx)?,
            pk_idx,
            order_idx,
            source: HashMap::new(),
        };
        let mut position = 0u32;
        for (b, sel) in source.parts() {
            let n = sel.len(b.num_rows());
            if n == 0 {
                continue;
            }
            let select = |idx: &[usize]| -> Result<Vec<ArrayRef>> {
                idx.iter().map(|i| sel.select_array(b.column(*i))).collect()
            };
            let keys = select(&guard.pk_idx)?;
            let matchable: Vec<bool> = (0..n).map(|i| keys.iter().all(|k| k.is_valid(i))).collect();
            let key_rows = guard.key_converter.convert_columns(&keys)?;
            let order_rows = guard
                .order_converter
                .convert_columns(&select(&guard.order_idx)?)?;
            for (i, matchable) in matchable.into_iter().enumerate() {
                if matchable {
                    guard.source.insert(
                        key_rows.row(i).as_ref().into(),
                        SourceOrder {
                            order: order_rows.row(i).as_ref().into(),
                            position: position + i as u32,
                        },
                    );
                }
            }
            position += n as u32;
        }
        Ok(Some(guard))
    }

    /// Clear the hits of `batch` (a stored batch in the table schema) whose source row is
    /// older, and return those source rows' positions.
    fn keep_newer_stored(&self, batch: &RecordBatch, hits: &mut [bool]) -> Result<Vec<u32>> {
        if !hits.iter().any(|h| *h) {
            return Ok(Vec::new());
        }
        let columns = |idx: &[usize]| -> Vec<ArrayRef> {
            idx.iter().map(|i| batch.column(*i).clone()).collect()
        };
        let keys = self.key_converter.convert_columns(&columns(&self.pk_idx))?;
        let orders = self
            .order_converter
            .convert_columns(&columns(&self.order_idx))?;
        let mut skipped = Vec::new();
        for (i, hit) in hits.iter_mut().enumerate() {
            if !*hit {
                continue;
            }
            if let Some(source) = self.source.get(keys.row(i).as_ref()) {
                if source.order.as_ref() < orders.row(i).as_ref() {
                    *hit = false;
                    skipped.push(source.position);
                }
            }
        }
        Ok(skipped)
    }
}

/// A landed [`commit_partition_overwrite`].
pub(crate) struct Committed {
    pub(crate) version: i64,
    pub(crate) state: DeltaTableState,
    pub(crate) commit_ms: u64,
    pub(crate) maintenance_ms: u64,
}

/// Commit a rewrite's Remove and Add actions as one partition-overwrite `Write`, then run
/// log maintenance on a checkpoint boundary.
pub(crate) async fn commit_partition_overwrite(
    table: &DeltaTable,
    snapshot: &DeltaTableState,
    actions: Vec<Action>,
    partition_columns: &[String],
    max_retries: usize,
    commit_metadata: Option<HashMap<String, Value>>,
) -> Result<Committed> {
    let commit_started = Instant::now();
    let predicate = partition_columns.first().map(|c| {
        let vals: Vec<String> = actions
            .iter()
            .filter_map(|a| match a {
                Action::Add(add) => add.partition_values.get(c).cloned().flatten(),
                // A file can be removed from a partition that receives no new file.
                Action::Remove(remove) => remove
                    .partition_values
                    .as_ref()
                    .and_then(|p| p.get(c).cloned().flatten()),
                _ => None,
            })
            .collect::<HashSet<_>>()
            .into_iter()
            .map(|v| format!("'{}'", v.replace('\'', "''")))
            .collect();
        format!("{c} IN ({})", vals.join(", "))
    });

    let operation = DeltaOperation::Write {
        mode: SaveMode::Overwrite,
        partition_by: if partition_columns.is_empty() {
            None
        } else {
            Some(partition_columns.to_vec())
        },
        predicate,
    };

    // Checkpoint + expired-log cleanup are kept OUT of delta-rs's post-commit hook: a
    // hook failure (e.g. an S3 hiccup on the DeleteObjects call behind log cleanup)
    // propagates as an upsert error AFTER the commit is already durable, sending the
    // caller back to the delta-rs MERGE for a write that has in fact happened. They run
    // best-effort below instead.
    let mut props = CommitProperties::default()
        .with_max_retries(max_retries)
        .with_create_checkpoint(false)
        .with_cleanup_expired_logs(Some(false));
    if let Some(md) = commit_metadata {
        props = props.with_metadata(md);
    }

    let checkpoint_interval = snapshot.table_config().checkpoint_interval().get();
    let cleanup_enabled = snapshot.table_config().enable_expired_log_cleanup();

    let finalized = CommitBuilder::from(props)
        .with_actions(actions)
        .build(Some(snapshot), table.log_store(), operation)
        .await?;
    let commit_ms = commit_started.elapsed().as_millis() as u64;

    let mut maintenance_ms = 0;
    if (finalized.version() + 1) % checkpoint_interval == 0 {
        let maintenance_started = Instant::now();
        best_effort_log_maintenance(table, finalized.version(), cleanup_enabled).await;
        maintenance_ms = maintenance_started.elapsed().as_millis() as u64;
    }
    Ok(Committed {
        version: i64::try_from(finalized.version())
            .map_err(|_| Error::Generic("committed version overflows i64".into()))?,
        state: finalized.snapshot,
        commit_ms,
        maintenance_ms,
    })
}

/// Checkpoint and expired-log cleanup after a durable commit, tolerating failure: the
/// data is committed, so a maintenance error must never fail the upsert -- it is logged
/// and the next boundary commit retries. The caller gates this on the table's
/// `checkpoint_interval` boundary; cleanup therefore also runs per boundary rather than
/// per commit (as delta-rs's hook does) -- cleanup can only delete logs behind a
/// checkpoint anyway, and gating it cuts the bulk-delete traffic by the interval factor.
pub(crate) async fn best_effort_log_maintenance(
    table: &DeltaTable,
    version: u64,
    cleanup_enabled: bool,
) {
    let result: std::result::Result<(), (&'static str, deltalake::DeltaTableError)> = async {
        let mut post = table.clone();
        post.update_incremental(None)
            .await
            .map_err(|e| ("refresh", e))?;
        create_checkpoint(&post, None)
            .await
            .map_err(|e| ("checkpoint", e))?;
        if cleanup_enabled {
            cleanup_metadata(&post, None)
                .await
                .map_err(|e| ("cleanup", e))?;
        }
        Ok(())
    }
    .await;

    if let Err((op, e)) = result {
        warn!(
            version,
            op,
            error = %e,
            "post-commit log maintenance failed; the commit itself is durable and the \
             next checkpoint-boundary commit retries"
        );
        counter!("deltalite_log_maintenance_failures_total", "op" => op).increment(1);
    }
}

/// Explicit argument > table property (already folded with delta-rs's default by the
/// caller). Zero/absent explicit values fall through to the table's value.
pub(crate) fn resolve_target_file_size(explicit: Option<usize>, table_value: usize) -> usize {
    match explicit {
        Some(v) if v > 0 => v,
        _ => table_value,
    }
}

/// Estimate what this upsert keeps resident: the cast source batches plus the PK set
/// that will be built over them.
fn source_footprint(
    batches: &[RecordBatch],
    table_schema: &SchemaRef,
    primary_keys: &[String],
    order_columns: &[String],
) -> Result<SourceFootprint> {
    let source_bytes: usize = batches.iter().map(RecordBatch::get_array_memory_size).sum();
    let rows: usize = batches.iter().map(RecordBatch::num_rows).sum();
    let column_bytes = |name: &String| -> Result<usize> {
        let idx = table_schema.index_of(name).map_err(|_| {
            Error::SchemaMismatch(format!("column '{name}' not found in table schema"))
        })?;
        Ok(batches
            .iter()
            .map(|b| b.column(idx).get_array_memory_size())
            .sum::<usize>())
    };
    let mut pk_bytes = 0usize;
    for pk in primary_keys {
        pk_bytes += column_bytes(pk)?;
    }
    let mut pk_set_bytes = estimate_pk_set_bytes(pk_bytes, rows);
    if !order_columns.is_empty() {
        let mut order_bytes = 0usize;
        for column in order_columns {
            order_bytes += column_bytes(column)?;
        }
        pk_set_bytes = pk_set_bytes.saturating_add(estimate_pk_set_bytes(
            pk_bytes.saturating_add(order_bytes),
            rows,
        ));
    }
    Ok(SourceFootprint {
        source_bytes,
        pk_set_bytes,
    })
}

/// Refuse tables whose features would make a blind file rewrite unsafe.
pub(crate) fn ensure_supported_table(table: &DeltaTable) -> Result<()> {
    let snapshot = table.snapshot()?;
    let protocol = snapshot.protocol();

    let has = |feats: Option<&[String]>, name: &str| {
        feats.map(|f| f.iter().any(|x| x == name)).unwrap_or(false)
    };
    let reader: Option<Vec<String>> = protocol
        .reader_features()
        .map(|f| f.iter().map(|x| x.to_string()).collect());
    let writer: Option<Vec<String>> = protocol
        .writer_features()
        .map(|f| f.iter().map(|x| x.to_string()).collect());

    for (kind, feats) in [("reader", &reader), ("writer", &writer)] {
        let slice = feats.as_deref();
        for bad in ["deletionVectors", "columnMapping"] {
            if has(slice, bad) {
                return Err(Error::Unsupported(format!(
                    "table declares {kind} feature '{bad}', which deltalite cannot safely \
                     rewrite (a blind file rewrite would resurrect deleted rows or write \
                     wrongly-named columns)"
                )));
            }
        }
    }

    // `invariants` / `checkConstraints` as declared writer features (writer protocol v7):
    // deltalite's raw `RecordBatchWriter` evaluates neither, so a rewrite that inserts
    // source rows could persist ones that violate them. The legacy pre-v7 CHECK-constraint
    // form is caught below via `delta.constraints.*` config.
    for bad in ["invariants", "checkConstraints"] {
        if has(writer.as_deref(), bad) {
            return Err(Error::Unsupported(format!(
                "table declares writer feature '{bad}', which deltalite's writer does not \
                 enforce and could persist violating rows"
            )));
        }
    }

    let metadata = snapshot.metadata();
    let config = metadata.configuration();
    let is_true = |key: &str| {
        config
            .get(key)
            .map(|v| v.eq_ignore_ascii_case("true"))
            .unwrap_or(false)
    };

    if is_true("delta.enableDeletionVectors") {
        return Err(Error::Unsupported(
            "table has delta.enableDeletionVectors=true; deltalite cannot safely rewrite it".into(),
        ));
    }

    // A full file rewrite emits no `_change_data`, so the CDF a reader replays would be
    // wrong; deltalite must not silently corrupt it.
    if is_true("delta.enableChangeDataFeed") {
        return Err(Error::Unsupported(
            "table has delta.enableChangeDataFeed=true; deltalite's blind file rewrite would \
             not emit change-data-feed entries and would corrupt the feed"
                .into(),
        ));
    }

    // Upsert tombstones and rewrites files, which an append-only table forbids.
    if is_true("delta.appendOnly") {
        return Err(Error::Unsupported(
            "table has delta.appendOnly=true; deltalite rewrites and removes files, which an \
             append-only table forbids"
                .into(),
        ));
    }

    // CHECK constraints (`delta.constraints.<name>`) and column invariants are enforced by
    // delta-rs's merge/write path, not by the raw `RecordBatchWriter` deltalite uses, so a
    // rewrite could persist rows violating them. Refuse rather than write unchecked data.
    if let Some(name) = config
        .keys()
        .find_map(|k| k.strip_prefix("delta.constraints."))
    {
        return Err(Error::Unsupported(format!(
            "table declares CHECK constraint '{name}'; deltalite's writer does not enforce \
             constraints and could persist violating rows"
        )));
    }

    // Legacy column mapping (minReaderVersion=2/minWriterVersion=5, as Spark writes it)
    // carries no reader/writer *feature* list, so the check above cannot see it. Without
    // this, such a table only fails later inside `RecordBatchWriter::for_table` with a
    // generic error -- safe, but by luck rather than by design.
    if let Some(mode) = config.get("delta.columnMapping.mode") {
        if !mode.eq_ignore_ascii_case("none") {
            return Err(Error::Unsupported(format!(
                "table has delta.columnMapping.mode={mode}; deltalite cannot safely rewrite \
                 it (physical column names differ from logical ones)"
            )));
        }
    }
    Ok(())
}

/// Plan which rows of which source batches belong to each distinct partition value,
/// without copying any row data. Returns groups in first-seen order (scanning batches
/// in order, rows in order), the same deterministic order the eager split produced.
///
/// Partition values are compared as their Delta string representation, which is what the
/// log stores and what the writer uses to build the Hive path. NULL partition values are
/// rejected here, before any worker starts.
fn plan_partition_sources(
    batches: &Arc<Vec<RecordBatch>>,
    partition_col: Option<&str>,
) -> Result<Vec<(String, PartitionSource)>> {
    let n_batches = batches.len();
    let total_rows: usize = batches.iter().map(RecordBatch::num_rows).sum();

    let Some(col) = partition_col else {
        // Unpartitioned: one group covering every row of every batch, zero-copy.
        return Ok(vec![(
            WHOLE_TABLE.to_string(),
            PartitionSource {
                batches: batches.clone(),
                sel: (0..n_batches).map(|bi| (bi, RowSel::All)).collect(),
                rows: total_rows,
            },
        )]);
    };

    // Preserve first-seen order for deterministic behaviour.
    let mut order: Vec<String> = Vec::new();
    // partition value -> (batch index, ascending row indices) for contributing
    // batches only. Sparse: cost is O(total rows + contributing pairs), never
    // O(partitions x batches).
    let mut indices: HashMap<String, Vec<(usize, Vec<u32>)>> = HashMap::new();
    let mut row_base = 0usize;

    for (bi, batch) in batches.iter().enumerate() {
        if batch.num_rows() > u32::MAX as usize {
            return Err(Error::Generic(format!(
                "source batch has {} rows, more than a single batch supports",
                batch.num_rows()
            )));
        }
        let idx = batch.schema().index_of(col).map_err(|_| {
            Error::SchemaMismatch(format!(
                "partition column '{col}' is missing from the incoming batch"
            ))
        })?;
        let as_str = arrow_cast::cast(batch.column(idx), &DataType::Utf8)?;
        let as_str = as_str
            .as_any()
            .downcast_ref::<StringArray>()
            .ok_or_else(|| Error::Generic("partition column did not cast to Utf8".into()))?;

        for i in 0..batch.num_rows() {
            if as_str.is_null(i) {
                return Err(Error::Generic(format!(
                    "partition column '{col}' contains NULL at row {}; \
                     Delta partition values must not be null",
                    row_base + i
                )));
            }
            let v = as_str.value(i);
            if !indices.contains_key(v) {
                order.push(v.to_string());
                indices.insert(v.to_string(), Vec::new());
            }
            // The key was just inserted if absent, so this lookup cannot fail.
            if let Some(parts) = indices.get_mut(v) {
                match parts.last_mut() {
                    Some((last_bi, rows)) if *last_bi == bi => rows.push(i as u32),
                    _ => parts.push((bi, vec![i as u32])),
                }
            }
        }
        row_base += batch.num_rows();
    }

    let mut out = Vec::with_capacity(order.len());
    for v in order {
        let parts = indices.remove(&v).ok_or_else(|| {
            Error::Generic("internal: partition index vanished during planning".into())
        })?;
        let rows: usize = parts.iter().map(|(_, idx)| idx.len()).sum();
        let sel: Vec<(usize, RowSel)> = parts
            .into_iter()
            .map(|(bi, idx)| {
                let n = batches[bi].num_rows();
                (bi, RowSel::from_indices(idx, n))
            })
            .collect();
        out.push((
            v,
            PartitionSource {
                batches: batches.clone(),
                sel,
                rows,
            },
        ));
    }
    Ok(out)
}

/// Min/max of the partition's selected rows of one column, as JSON values comparable
/// against Add-action stats. Only the selected rows of the (narrow) PK column are ever
/// materialised, and only transiently.
fn source_pk_range(source: &PartitionSource, col_idx: usize) -> Result<Option<(Value, Value)>> {
    let mut acc: Option<(Value, Value)> = None;
    for chunk in source.select_column(col_idx)? {
        if let Some((mn, mx)) = min_max_json(chunk.as_ref()) {
            acc = Some(match acc {
                None => (mn, mx),
                Some((amn, amx)) => (
                    if matches!(json_cmp(&mn, &amn), Some(std::cmp::Ordering::Less)) {
                        mn
                    } else {
                        amn
                    },
                    if matches!(json_cmp(&mx, &amx), Some(std::cmp::Ordering::Greater)) {
                        mx
                    } else {
                        amx
                    },
                ),
            });
        }
    }
    Ok(acc)
}

/// Live files of each partition in `values` (aligned with it), from ONE pass over the
/// snapshot's live files. Filtering the snapshot once per partition costs O(partitions x
/// live files): seconds of planning for a sync that touches a thousand partitions of a
/// table with ten thousand files.
///
/// Each list keeps the snapshot's file order, as the per-partition filter did. Where
/// the index cannot reproduce the filter's equality exactly, this falls back to it.
pub(crate) async fn list_files_by_partition(
    table: &DeltaTable,
    partition_col: Option<&str>,
    values: &[&str],
) -> Result<Vec<Vec<TargetFile>>> {
    if let Some(col) = partition_col {
        if let Some(files) = index_partition_files(table, col, values).await? {
            return Ok(files);
        }
        debug!(
            partition_col = col,
            "partition file index not applicable, filtering the snapshot per partition"
        );
    }
    let mut out = Vec::with_capacity(values.len());
    for value in values {
        out.push(list_partition_files(table, partition_col, value).await?);
    }
    Ok(out)
}

/// The one-pass index behind [`list_files_by_partition`]. A file belongs to a partition
/// value exactly when the delta-rs partition filter `col = value` keeps it: both sides
/// are parsed into typed scalars by the kernel's own `parse_scalar` (the filter's parser),
/// and a value that parses to NULL (the empty string) selects the NULL partition, as the
/// filter's `IS NULL` rewrite does. Only the touched partitions' files are materialised.
///
/// Returns `None` when the index cannot reproduce the filter exactly: a floating-point
/// or non-primitive partition column, a value that does not parse (the filter then
/// raises the same error), or a file without parsed partition values.
async fn index_partition_files(
    table: &DeltaTable,
    col: &str,
    values: &[&str],
) -> Result<Option<Vec<Vec<TargetFile>>>> {
    let schema = table.snapshot()?.schema();
    let Some(ptype) = schema
        .field(col)
        .and_then(|f| f.data_type().as_primitive_opt())
    else {
        return Ok(None);
    };

    // Distinct source strings can parse to the same scalar ("7" and "07" on a long
    // column); each still gets the files, exactly as separate filter calls would.
    let mut wanted: HashMap<PartitionKey, Vec<usize>> = HashMap::with_capacity(values.len());
    for (i, value) in values.iter().enumerate() {
        let Ok(scalar) = ptype.parse_scalar(value) else {
            return Ok(None);
        };
        let Some(key) = PartitionKey::from_scalar(&scalar) else {
            return Ok(None);
        };
        wanted.entry(key).or_default().push(i);
    }

    note_snapshot_scan();
    let mut out: Vec<Vec<TargetFile>> = values.iter().map(|_| Vec::new()).collect();
    let mut views = table.get_active_add_actions_by_partitions(&[]);
    while let Some(view) = views.try_next().await? {
        let Some(key) = file_partition_key(&view, col) else {
            return Ok(None);
        };
        if let Some(slots) = wanted.get(&key) {
            for &i in slots {
                out[i].push(target_file(&view));
            }
        }
    }
    Ok(Some(out))
}

fn file_partition_key(view: &LogicalFileView, col: &str) -> Option<PartitionKey> {
    let parsed = view.partition_values()?;
    let idx = parsed.fields().iter().position(|f| f.name() == col)?;
    PartitionKey::from_scalar(parsed.values().get(idx)?)
}

/// Hashable form of a parsed partition value, for the types whose SQL equality is plain
/// value equality. Floats are left out: SQL equality has `-0.0 = 0.0` and `NaN != NaN`,
/// which a bitwise key would get wrong. All values of one column share a type, so
/// collapsing the integer-backed types into one variant cannot conflate two values.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum PartitionKey {
    Null,
    Int(i64),
    Bool(bool),
    Str(String),
    Bytes(Vec<u8>),
    Decimal(i128),
}

impl PartitionKey {
    fn from_scalar(scalar: &Scalar) -> Option<Self> {
        Some(match scalar {
            Scalar::Null(_) => Self::Null,
            Scalar::Byte(v) => Self::Int(i64::from(*v)),
            Scalar::Short(v) => Self::Int(i64::from(*v)),
            Scalar::Integer(v) | Scalar::Date(v) => Self::Int(i64::from(*v)),
            Scalar::Long(v) | Scalar::Timestamp(v) | Scalar::TimestampNtz(v) => Self::Int(*v),
            Scalar::Boolean(v) => Self::Bool(*v),
            Scalar::String(v) => Self::Str(v.clone()),
            Scalar::Binary(v) => Self::Bytes(v.clone()),
            Scalar::Decimal(d) => Self::Decimal(d.bits()),
            _ => return None,
        })
    }
}

#[cfg(test)]
thread_local! {
    static SNAPSHOT_SCANS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// Counts full passes over the snapshot's files, so a test can assert planning makes
/// one per upsert rather than one per touched partition.
fn note_snapshot_scan() {
    #[cfg(test)]
    SNAPSHOT_SCANS.with(|c| c.set(c.get() + 1));
}

async fn list_partition_files(
    table: &DeltaTable,
    partition_col: Option<&str>,
    value: &str,
) -> Result<Vec<TargetFile>> {
    let filters = match partition_col {
        Some(c) => vec![PartitionFilter {
            key: c.to_string(),
            value: PartitionValue::Equal(value.to_string()),
        }],
        None => vec![],
    };

    note_snapshot_scan();
    let views: Vec<_> = table
        .get_active_add_actions_by_partitions(&filters)
        .try_collect()
        .await?;

    Ok(views.iter().map(target_file).collect())
}

fn target_file(v: &LogicalFileView) -> TargetFile {
    TargetFile {
        path: v.path().to_string(),
        size: v.size() as u64,
        stats: v.stats(),
        remove: v.remove_action(true),
        metadata: None,
        num_records: v.num_records().map(|n| n as u64),
        index: IndexDecision::Undecided,
    }
}

/// Open a Parquet stream builder for `f`. A footer the probe already parsed is reused
/// without I/O; otherwise the footer is read with [`FOOTER_SIZE_HINT`] so it arrives in
/// one round trip.
///
/// A file no larger than the hint, or for [`FileRead::AllColumns`] no larger than
/// [`WHOLE_FILE_READ_MAX`] and the fetch cap, is read whole in one request (see
/// `crate::smallfile`). The fetch permit for those bytes is taken before the request and
/// returned with the builder; it is the reader's one fetch permit for this file, so the
/// caller must not take another.
pub(crate) async fn open_builder(
    store: &Arc<dyn ObjectStore>,
    f: &TargetFile,
    budgets: &Budgets,
    read: FileRead,
) -> Result<(
    ParquetRecordBatchStreamBuilder<ParquetObjectReader>,
    Option<FetchPermit>,
)> {
    let path = Path::parse(&f.path)
        .map_err(|e| Error::Generic(format!("bad data file path {:?}: {e}", f.path)))?;
    if let Some(meta) = &f.metadata {
        let reader = ParquetObjectReader::new(store.clone(), path).with_file_size(f.size);
        let arrow_meta = ArrowReaderMetadata::try_new(meta.clone(), Default::default())?;
        return Ok((
            ParquetRecordBatchStreamBuilder::new_with_metadata(reader, arrow_meta),
            None,
        ));
    }
    let whole_max = match read {
        FileRead::Columns => FOOTER_SIZE_HINT,
        FileRead::AllColumns => WHOLE_FILE_READ_MAX
            .min(budgets.fetch_cap_bytes())
            .max(FOOTER_SIZE_HINT),
    };
    if reads_whole(f.size, whole_max as u64) {
        let fetch = budgets.acquire_fetch(f.size as usize).await?;
        if let Some(file) = fetch_small_file(store, &path, f.size).await? {
            let store: Arc<dyn ObjectStore> =
                Arc::new(SmallFileStore::new(store.clone(), path.clone(), file));
            let reader = ParquetObjectReader::new(store, path).with_file_size(f.size);
            return Ok((
                ParquetRecordBatchStreamBuilder::new(
                    reader.with_footer_size_hint(FOOTER_SIZE_HINT),
                )
                .await?,
                Some(fetch),
            ));
        }
    }
    let reader = ParquetObjectReader::new(store.clone(), path).with_file_size(f.size);
    Ok((
        ParquetRecordBatchStreamBuilder::new(reader.with_footer_size_hint(FOOTER_SIZE_HINT))
            .await?,
        None,
    ))
}

/// Drop files whose Add-action stats prove they hold no match: min/max disjointness on
/// the first PK column, or a PK column that is entirely NULL in the file (SQL NULL never
/// matches, so such a file cannot contain a matched row). Both checks are exact
/// negatives; anything unprovable stays in the rewrite set. Returns (files to rewrite,
/// count carried over untouched).
fn prune_by_pk_stats(
    files: Vec<TargetFile>,
    src_range: Option<&(Value, Value)>,
    primary_keys: &[String],
) -> (Vec<TargetFile>, usize) {
    let mut rewrite = Vec::with_capacity(files.len());
    let mut carried = 0usize;
    for f in files {
        if file_cannot_match(&f, primary_keys, src_range) {
            carried += 1;
        } else {
            rewrite.push(f);
        }
    }
    (rewrite, carried)
}

fn file_cannot_match(
    f: &TargetFile,
    primary_keys: &[String],
    src_range: Option<&(Value, Value)>,
) -> bool {
    let Some(stats) = &f.stats else { return false };
    let Ok(parsed): std::result::Result<Value, _> = serde_json::from_str(stats) else {
        return false;
    };

    // A PK column that is NULL in every row of the file (e.g. it was added by schema
    // evolution after the file was written) means no row of the file can match.
    if let Some(n) = parsed.get("numRecords").and_then(Value::as_i64) {
        if n == 0 {
            return true;
        }
        if let Some(nulls) = parsed.get("nullCount") {
            for pk in primary_keys {
                if nulls.get(pk).and_then(Value::as_i64) == Some(n) {
                    return true;
                }
            }
        }
    }

    let pk0 = &primary_keys[0];
    let Some((src_min, src_max)) = src_range else {
        return false;
    };
    let fmin = parsed.get("minValues").and_then(|m| m.get(pk0));
    let fmax = parsed.get("maxValues").and_then(|m| m.get(pk0));
    let (Some(fmin), Some(fmax)) = (fmin, fmax) else {
        return false;
    };
    // file_max < src_min  ||  file_min > src_max
    matches!(json_cmp(fmax, src_min), Some(std::cmp::Ordering::Less))
        || matches!(json_cmp(fmin, src_max), Some(std::cmp::Ordering::Greater))
}

pub(crate) fn json_cmp(a: &Value, b: &Value) -> Option<std::cmp::Ordering> {
    match (a, b) {
        (Value::String(x), Value::String(y)) => Some(x.cmp(y)),
        (Value::Number(x), Value::Number(y)) => x.as_f64()?.partial_cmp(&y.as_f64()?),
        _ => None,
    }
}

pub(crate) fn min_max_json(col: &dyn Array) -> Option<(Value, Value)> {
    use arrow_array::cast::AsArray;
    use arrow_array::types::*;

    macro_rules! num {
        ($t:ty) => {{
            let a = col.as_primitive::<$t>();
            let mut mn = None;
            let mut mx = None;
            for i in 0..a.len() {
                if a.is_null(i) {
                    continue;
                }
                let v = a.value(i);
                mn = Some(mn.map_or(
                    v,
                    |m: <$t as ArrowPrimitiveType>::Native| {
                        if v < m {
                            v
                        } else {
                            m
                        }
                    },
                ));
                mx = Some(mx.map_or(
                    v,
                    |m: <$t as ArrowPrimitiveType>::Native| {
                        if v > m {
                            v
                        } else {
                            m
                        }
                    },
                ));
            }
            match (mn, mx) {
                (Some(a), Some(b)) => Some((
                    Value::Number(serde_json::Number::from(i64::from(a))),
                    Value::Number(serde_json::Number::from(i64::from(b))),
                )),
                _ => None,
            }
        }};
    }

    match col.data_type() {
        DataType::Utf8 => {
            let a = col.as_string::<i32>();
            let mut mn: Option<&str> = None;
            let mut mx: Option<&str> = None;
            for i in 0..a.len() {
                if a.is_null(i) {
                    continue;
                }
                let v = a.value(i);
                mn = Some(mn.map_or(v, |m| if v < m { v } else { m }));
                mx = Some(mx.map_or(v, |m| if v > m { v } else { m }));
            }
            match (mn, mx) {
                (Some(a), Some(b)) => {
                    Some((Value::String(a.to_string()), Value::String(b.to_string())))
                }
                _ => None,
            }
        }
        DataType::Int64 => num!(Int64Type),
        DataType::Int32 => num!(Int32Type),
        DataType::Int16 => num!(Int16Type),
        DataType::Int8 => num!(Int8Type),
        _ => None,
    }
}

/// Append a constant partition column to a batch read from a data file.
///
/// Delta stores partition columns in the path, not in the Parquet file, so a row group
/// read back from storage is missing the column that the writer needs in order to route
/// the rows back to the same partition. Getting this wrong would silently misroute
/// rewritten rows.
pub(crate) fn add_partition_column(
    batch: &RecordBatch,
    name: &str,
    value: &str,
) -> Result<RecordBatch> {
    let n = batch.num_rows();
    let arr: Arc<dyn Array> = Arc::new(StringArray::from(vec![value; n]));
    let mut fields: Vec<Field> = batch
        .schema()
        .fields()
        .iter()
        .map(|f| f.as_ref().clone())
        .collect();
    fields.push(Field::new(name, DataType::Utf8, false));
    let mut cols = batch.columns().to_vec();
    cols.push(arr);
    Ok(RecordBatch::try_new(Arc::new(Schema::new(fields)), cols)?)
}

/// Where one PK column of a candidate file comes from during the probe.
enum PkSource {
    /// Physically present in the Parquet file; read via projection pushdown.
    Physical,
    /// The partition column: not stored in the data file, constant for every row.
    PartitionConst,
}

/// Assemble the PK columns (in PK order, cast to the table schema's PK types) for a
/// probe batch. `batch` is `None` only in the all-`PartitionConst` case.
fn build_pk_columns(
    primary_keys: &[String],
    sources: &[PkSource],
    batch: Option<&RecordBatch>,
    num_rows: usize,
    partition_value: &str,
    pk_types: &[DataType],
) -> Result<Vec<Arc<dyn Array>>> {
    let cast_opts = CastOptions {
        safe: false,
        ..Default::default()
    };
    let mut cols: Vec<Arc<dyn Array>> = Vec::with_capacity(primary_keys.len());
    for (i, src) in sources.iter().enumerate() {
        let raw: Arc<dyn Array> = match src {
            PkSource::Physical => batch
                .and_then(|b| b.column_by_name(&primary_keys[i]))
                .cloned()
                .ok_or_else(|| {
                    Error::Generic(format!(
                        "probe projection lost PK column '{}'",
                        primary_keys[i]
                    ))
                })?,
            PkSource::PartitionConst => {
                Arc::new(StringArray::from(vec![partition_value; num_rows]))
            }
        };
        cols.push(if raw.data_type() == &pk_types[i] {
            raw
        } else {
            cast_with_options(&raw, &pk_types[i], &cast_opts)?
        });
    }
    Ok(cols)
}

/// Read ONLY the PK column(s) of `f` and return whether any row matches the source PK
/// set. Streams one projected batch at a time and short-circuits on the first hit, so
/// resident memory is a Parquet footer plus one narrow batch.
///
/// Exactness of the negative answer is what licenses skipping the file: a PK column
/// absent from the file reads as all-NULL, and SQL NULL never matches, so such a file
/// is an exact negative without any I/O beyond the footer.
///
/// The last value is whether the probe streamed every row the footer counts, so that the
/// collector saw every key of the file.
#[allow(clippy::too_many_arguments)]
async fn probe_file(
    store: &Arc<dyn ObjectStore>,
    f: &TargetFile,
    pkset: &PkSet,
    table_schema: &SchemaRef,
    partition_col: &Option<String>,
    partition_value: &str,
    opts: &UpsertOptions,
    budgets: &Budgets,
    mut collector: Option<&mut KeyCollector>,
) -> Result<(bool, Arc<ParquetMetaData>, bool)> {
    let (builder, held_fetch) = open_builder(store, f, budgets, FileRead::Columns).await?;
    let metadata = builder.metadata().clone();
    let file_schema = builder.schema().clone();

    let pk_types = pk_types(table_schema, &opts.primary_keys)?;

    let mut sources: Vec<PkSource> = Vec::with_capacity(opts.primary_keys.len());
    let mut projection: Vec<usize> = Vec::new();
    for pk in &opts.primary_keys {
        if let Ok(idx) = file_schema.index_of(pk) {
            projection.push(idx);
            sources.push(PkSource::Physical);
        } else if partition_col.as_deref() == Some(pk.as_str()) {
            sources.push(PkSource::PartitionConst);
        } else {
            // The column is physically absent (file predates schema evolution): every
            // row has NULL for this PK component, and NULL never matches.
            return Ok((false, metadata, false));
        }
    }

    if projection.is_empty() {
        // Every PK component is the partition constant: all rows share one PK tuple, so
        // one synthetic row decides the whole file.
        let cols = build_pk_columns(
            &opts.primary_keys,
            &sources,
            None,
            1,
            partition_value,
            &pk_types,
        )?;
        let hashes = collector.as_mut().and_then(|c| c.reserve(1));
        return Ok((pkset.probe_columns(&cols, 1, hashes)?, metadata, false));
    }

    // Fetch budget before any data is fetched; held until the stream is gone.
    let fetch = match held_fetch {
        Some(fetch) => fetch,
        None => {
            budgets
                .acquire_fetch(max_row_group_fetch_bytes(
                    builder.metadata(),
                    Some(&projection),
                ))
                .await?
        }
    };
    let mask = ProjectionMask::roots(builder.parquet_schema(), projection);
    let batch_rows = byte_bounded_batch_rows(
        builder.metadata(),
        INITIAL_PROBE_ESTIMATE_BYTES,
        opts.read_batch_size,
    );
    let mut stream = builder
        .with_projection(mask)
        .with_batch_size(batch_rows)
        .build()?;

    // Probe batches are narrow (PK columns only) but still decoded data; budget them
    // like the rewrite path so `probe_concurrency x partitions x upserts` cannot hold
    // unaccounted memory. Estimate-then-top-up, same as `filter_file`.
    let mut estimate_bytes = INITIAL_PROBE_ESTIMATE_BYTES;
    let mut rows_seen = 0usize;
    loop {
        let mut permit = budgets.acquire_bytes(estimate_bytes).await?;
        let Some(batch) = stream.try_next().await? else {
            break;
        };
        rows_seen += batch.num_rows();
        let actual = batch.get_array_memory_size();
        budgets.top_up(&mut permit, actual).await?;
        estimate_bytes = actual.max(16 * 1024);
        let cols = build_pk_columns(
            &opts.primary_keys,
            &sources,
            Some(&batch),
            batch.num_rows(),
            partition_value,
            &pk_types,
        )?;
        let hashes = collector.as_mut().and_then(|c| c.reserve(batch.num_rows()));
        let hit = pkset.probe_columns(&cols, batch.num_rows(), hashes)?;
        drop(permit);
        if hit {
            drop(stream);
            drop(fetch);
            return Ok((true, metadata, false));
        }
    }
    drop(stream);
    drop(fetch);
    let complete = i64::try_from(rows_seen).ok() == Some(metadata.file_metadata().num_rows());
    Ok((false, metadata, complete))
}

/// What the probe cache contributes to one partition's probe.
struct ProbeCacheView<'a> {
    cache: Arc<ProbeCache>,
    table_url: &'a str,
    signature: u64,
    /// Sorted hashes of the source keys the partition matches.
    source_hashes: Arc<[u64]>,
}

/// Result of [`probe_files`].
struct Probed {
    /// Files that contain at least one match, in input order.
    keep: Vec<TargetFile>,
    /// Files proven match-free.
    skipped: usize,
    /// Files decided from the probe cache, with no read.
    cached: usize,
    index: PartitionIndexOutcome,
}

/// Probe `files` with bounded concurrency. Order is preserved. Up to one reader wave of
/// kept files carries the footer its probe parsed; retaining every hit footer would make
/// memory grow with the partition's file count before rewrites start.
///
/// With a cache, a cached file is decided from its key hashes, and a probed file that
/// holds no match is cached: the probe read all of its keys to prove that. A file that
/// holds a match is not cached, because this upsert removes it.
///
/// With the PK index, planning may have decided a file already (`TargetFile::index`). In
/// mode `On` such a file is not read; in `Shadow` it is probed and the two answers are
/// compared. A probed file without a valid entry that holds no match becomes a learned
/// entry for the segment instead of a cache entry (the cache gets it after the commit).
#[allow(clippy::too_many_arguments)]
async fn probe_files(
    store: &Arc<dyn ObjectStore>,
    files: Vec<TargetFile>,
    pkset: &PkSet,
    table_schema: &SchemaRef,
    partition_col: &Option<String>,
    partition_value: &str,
    opts: &UpsertOptions,
    budgets: &Budgets,
    cache: Option<&ProbeCacheView<'_>>,
    index: Option<&UpsertIndex>,
) -> Result<Probed> {
    let results = futures::stream::iter(files.into_iter().map(|f| {
        let store = store.clone();
        async move {
            let shadow = index.is_some_and(UpsertIndex::shadow);
            match f.index {
                IndexDecision::Cache { hit } => return Ok::<_, Error>((f, hit, None, true, None)),
                IndexDecision::Index { hit } if !shadow => {
                    return Ok((f, hit, None, false, None));
                }
                _ => {}
            }
            let key = cache.map(|c| file_key(c.table_url, &f.path));
            if let (Some(c), Some(key), IndexDecision::Undecided) = (cache, &key, f.index) {
                if let Some(hashes) = c.cache.get(key, c.signature) {
                    let hit = sorted_intersect(&c.source_hashes, &hashes);
                    return Ok((f, hit, None, true, None));
                }
            }
            let learn = index.filter(|ix| ix.should_learn(&f.path, f.index));
            let mut collector = match learn {
                Some(ix) => Some(ix.pool.collector()),
                None => cache.and_then(|c| c.cache.collector()),
            };
            let (hit, metadata, complete) = probe_file(
                &store,
                &f,
                pkset,
                table_schema,
                partition_col,
                partition_value,
                opts,
                budgets,
                collector.as_mut(),
            )
            .await?;
            let learned = match (learn, collector) {
                (Some(ix), Some(collector)) if !hit => {
                    let mut fallbacks = Fallbacks::default();
                    let entry = if complete {
                        learned_entry(
                            &f.path,
                            f.size,
                            f.num_records,
                            ix.partition_of(f.remove.partition_values.as_ref()),
                            metadata.file_metadata().num_rows(),
                            collector,
                            &mut fallbacks,
                        )
                    } else {
                        fallbacks.note("incomplete_probe");
                        None
                    };
                    Some((entry, fallbacks))
                }
                (None, Some(collector)) if !hit => {
                    if let (Some(c), Some(key)) = (cache, key) {
                        collector.store(&c.cache, key, c.signature);
                    }
                    None
                }
                _ => None,
            };
            Ok((f, hit, Some(metadata), false, learned))
        }
    }))
    .buffered(opts.probe_concurrency.max(1));
    futures::pin_mut!(results);

    let retained_footer_limit = opts.max_parallel_files.max(1);
    let mut out = Probed {
        keep: Vec::new(),
        skipped: 0,
        cached: 0,
        index: PartitionIndexOutcome::default(),
    };
    while let Some((mut f, hit, metadata, cached, learned)) = results.try_next().await? {
        out.cached += usize::from(cached);
        match (f.index, metadata.is_some()) {
            (IndexDecision::Index { .. }, false) => out.index.index_decided += 1,
            (decision, true) => out.index.shadow_check(decision, hit, &f.path),
            _ => {}
        }
        if let Some((entry, fallbacks)) = learned {
            out.index.entries.extend(entry);
            out.index.fallbacks.absorb(fallbacks);
        }
        if hit {
            if out.keep.len() < retained_footer_limit {
                f.metadata = metadata;
            }
            out.keep.push(f);
        } else {
            out.skipped += 1;
        }
    }
    Ok(out)
}

/// The table schema's types of the PK columns, in PK order.
fn pk_types(table_schema: &SchemaRef, primary_keys: &[String]) -> Result<Vec<DataType>> {
    primary_keys
        .iter()
        .map(|pk| {
            Ok(table_schema
                .field_with_name(pk)
                .map_err(|e| Error::Generic(format!("PK column lookup: {e}")))?
                .data_type()
                .clone())
        })
        .collect()
}

/// The probe-cache signature of this table's PK encoding.
fn pk_signature(
    table_schema: &SchemaRef,
    primary_keys: &[String],
    partition_col: &Option<String>,
) -> Result<u64> {
    Ok(cache_signature(
        primary_keys,
        &pk_types(table_schema, primary_keys)?,
        partition_col.as_deref(),
    ))
}

/// Per-file result from a reader task.
struct FileOutcome {
    rows_updated: usize,
    rows_copied: usize,
    /// Source positions the guard kept out, because the stored row is newer.
    skipped: Vec<u32>,
    remove: Action,
}

/// Open a full-width stream over `f` for a rewrite, holding the fetch permit for the
/// compressed bytes the reader will hold. The permit must outlive the stream.
pub(crate) async fn open_rewrite_stream(
    store: &Arc<dyn ObjectStore>,
    f: &TargetFile,
    budgets: &Budgets,
    read_ahead_row_groups: bool,
    read_batch_size: usize,
) -> Result<(ParquetRecordBatchStream<ParquetObjectReader>, FetchPermit)> {
    let (mut builder, held_fetch) = open_builder(store, f, budgets, FileRead::AllColumns).await?;
    // Reserve the compressed bytes the reader will hold before it fetches any data.
    // Taken once per file and before any decode budget (see `Budgets::acquire_fetch`).
    let fetch = match held_fetch {
        Some(fetch) => fetch,
        None => {
            let meta = builder.metadata().clone();
            let pair = max_row_group_pair_fetch_bytes(&meta);
            if read_ahead_row_groups
                && meta.num_row_groups() > 1
                && pair <= budgets.fetch_cap_bytes()
            {
                let path = Path::parse(&f.path)
                    .map_err(|e| Error::Generic(format!("bad data file path {:?}: {e}", f.path)))?;
                let read_ahead: Arc<dyn ObjectStore> =
                    Arc::new(ReadAheadStore::new(store.clone(), path.clone(), &meta));
                let reader = ParquetObjectReader::new(read_ahead, path).with_file_size(f.size);
                let arrow_meta = ArrowReaderMetadata::try_new(meta, Default::default())?;
                builder = ParquetRecordBatchStreamBuilder::new_with_metadata(reader, arrow_meta);
                budgets.acquire_fetch(pair).await?
            } else {
                budgets
                    .acquire_fetch(max_row_group_fetch_bytes(&meta, None))
                    .await?
            }
        }
    };
    let batch_rows = byte_bounded_batch_rows(
        builder.metadata(),
        INITIAL_DECODE_ESTIMATE_BYTES,
        read_batch_size,
    );
    Ok((builder.with_batch_size(batch_rows).build()?, fetch))
}

/// Stream one existing file, drop replaced rows, and send surviving batches to the
/// partition's writer task. Every batch sent carries byte-budget permits acquired
/// *before* the send; the writer releases them only after `write()` has copied the
/// batch into its buffer, so queued + in-write survivor data across the whole process
/// never exceeds the budgets.
#[allow(clippy::too_many_arguments)]
async fn filter_file(
    store: Arc<dyn ObjectStore>,
    f: TargetFile,
    pkset: Arc<PkSet>,
    table_schema: SchemaRef,
    partition_col: Option<String>,
    partition_value: String,
    opts: Arc<UpsertOptions>,
    budgets: Budgets,
    tx: mpsc::UnboundedSender<(RecordBatch, BudgetPermit)>,
    guard: Option<Arc<OrderGuard>>,
) -> Result<FileOutcome> {
    let (mut stream, fetch) = open_rewrite_stream(
        &store,
        &f,
        &budgets,
        opts.read_ahead_row_groups,
        opts.read_batch_size,
    )
    .await?;

    let mut rows_updated = 0usize;
    let mut rows_copied = 0usize;
    let mut skipped = Vec::new();
    // Pre-decode budget estimate, adapted to the last decoded batch so steady state
    // reserves roughly the right amount up front.
    let mut estimate_bytes = INITIAL_DECODE_ESTIMATE_BYTES;

    loop {
        // Budget BEFORE decoding: `try_next()` fully materialises a batch, so
        // acquiring afterwards would let every concurrent reader hold one unaccounted
        // decoded batch and the knob product (partitions x files x concurrent
        // upserts) would multiply resident memory. Reserve the estimate first, decode,
        // then top the permit up if the batch came out larger. The permits ride with
        // the data through filter and the writer queue, and are released by the
        // writer only after write().
        let mut permit = budgets.acquire_bytes(estimate_bytes).await?;
        let Some(batch) = stream.try_next().await? else {
            break;
        };
        let actual = batch.get_array_memory_size();
        budgets.top_up(&mut permit, actual).await?;
        estimate_bytes = actual.max(64 * 1024);

        // Old files may predate a column addition, and never carry the partition
        // column; restore both before probing so PK encodings line up.
        let batch = match (&partition_col, partition_value.as_str()) {
            (Some(c), v) => add_partition_column(&batch, c, v)?,
            _ => batch,
        };
        let batch = cast_to_schema(&batch, &table_schema)?;

        let mut hits = pkset.contains_rows(&batch)?;
        if let Some(guard) = &guard {
            skipped.extend(guard.keep_newer_stored(&batch, &mut hits)?);
        }
        let n_hits = hits.iter().filter(|h| **h).count();
        rows_updated += n_hits;

        if n_hits == batch.num_rows() {
            continue; // every row replaced; permits drop here and free their budget
        }
        let keep: arrow_array::BooleanArray = hits.iter().map(|h| Some(!*h)).collect();
        let survivors = filter_record_batch(&batch, &keep)?;
        rows_copied += survivors.num_rows();

        tx.send((survivors, permit))
            .map_err(|_| Error::Generic("writer task ended before its readers".into()))?;
    }
    // The fetched row-group bytes live in the stream; release the budget only after it.
    drop(stream);
    drop(fetch);

    Ok(FileOutcome {
        rows_updated,
        rows_copied,
        skipped,
        remove: Action::Remove(f.remove),
    })
}

/// Build the PK set of `source` and count its duplicate keys, without materialising the
/// full-width slice: only the (narrow) PK columns are selected, per source batch, and
/// dropped as soon as they are encoded into the set. The set persists across sub-batches,
/// so a duplicate anywhere in the rows counts.
fn source_pkset(
    source: &PartitionSource,
    table_schema: &SchemaRef,
    primary_keys: &[String],
    keep_hashes: bool,
) -> Result<(PkSet, usize)> {
    let mut pkset = PkSet::with_hashes(table_schema, primary_keys, keep_hashes)?;
    let mut pk_idx: Vec<usize> = Vec::with_capacity(primary_keys.len());
    for pk in primary_keys {
        pk_idx.push(table_schema.index_of(pk).map_err(|_| {
            Error::SchemaMismatch(format!(
                "primary key column '{pk}' not found in table schema"
            ))
        })?);
    }
    let mut duplicates = 0usize;
    for (b, sel) in source.parts() {
        let n = sel.len(b.num_rows());
        if n == 0 {
            continue;
        }
        let mut cols: Vec<Arc<dyn Array>> = Vec::with_capacity(pk_idx.len());
        for &ci in &pk_idx {
            cols.push(sel.select_array(b.column(ci))?);
        }
        duplicates += pkset.insert_columns(&cols, n)?;
    }
    Ok((pkset, duplicates))
}

#[allow(clippy::too_many_arguments)]
async fn rewrite_partition(
    table: &DeltaTable,
    work: PartitionWork,
    table_schema: SchemaRef,
    partition_col: Option<String>,
    opts: &Arc<UpsertOptions>,
    budgets: Budgets,
    target_file_size: usize,
    index: Option<Arc<UpsertIndex>>,
) -> Result<PartitionOutcome> {
    let PartitionWork {
        value,
        source,
        mut rewrite,
        mut carried,
        pkset: shared_pkset,
    } = work;

    // The set of every source key when matching across partitions (its NULL-key rows are
    // counted once, by the caller); else this partition's own.
    let (pkset, null_pk_rows) = match shared_pkset {
        Some(pkset) => (pkset, 0),
        None => {
            // Only the probe cache reads this set's hashes; without it the set matches
            // exactly and skips hashing every source key.
            let cache_on = opts.prune_strategy == PruneStrategy::Probe
                && opts.probe_cache.as_ref().is_some_and(|c| c.enabled());
            let (pkset, duplicates) =
                source_pkset(&source, &table_schema, &opts.primary_keys, cache_on)?;
            if duplicates > 0 {
                // Stricter than MERGE on purpose: MERGE errors on duplicates that match an
                // existing row but silently double-inserts ones that do not, breaking PK
                // uniqueness. Refusing here leaves the table byte-identical.
                return Err(Error::Generic(format!(
                    "source batch contains {duplicates} duplicate primary-key tuple(s) in \
                     partition '{value}'; the batch must be deduped keep-last before upsert"
                )));
            }
            let null_pk_rows = pkset.null_pk_rows;
            // Insert phase done; from here the set is read-only and shared by every reader.
            (Arc::new(pkset), null_pk_rows)
        }
    };
    let guard = OrderGuard::build(&source, &table_schema, opts)?.map(Arc::new);

    let mut writer = StreamingWriter::for_table(table)?;
    if let Some(ix) = &index {
        writer = writer.with_file_ids(ix.file_ids.clone());
    }
    let store: Arc<dyn ObjectStore> = table.object_store();
    let table_url = table.table_url().as_str().to_string();
    let cache = match opts.prune_strategy {
        PruneStrategy::Probe => opts.probe_cache.clone().filter(|c| c.enabled()),
        _ => None,
    };

    // Content-based file selection: keep only files that actually contain a matched
    // row, exactly as MERGE's join does. Files proven match-free are carried over --
    // neither read again, rewritten, nor tombstoned.
    let mut files_probed = 0usize;
    let mut files_probe_cached = 0usize;
    let mut index_outcome = PartitionIndexOutcome::default();
    let probe_started = Instant::now();
    if opts.prune_strategy == PruneStrategy::Probe && !rewrite.is_empty() {
        if pkset.is_empty() {
            // Every source row has a NULL PK component: nothing can match, so every
            // file is an exact negative without reading anything.
            carried += rewrite.len();
            rewrite = Vec::new();
        } else {
            let candidates = rewrite.len();
            let probe_cache = match &cache {
                Some(cache) => Some(ProbeCacheView {
                    cache: cache.clone(),
                    table_url: &table_url,
                    signature: pk_signature(&table_schema, &opts.primary_keys, &partition_col)?,
                    source_hashes: pkset.sorted_key_hashes().ok_or_else(|| {
                        Error::Generic("probe cache view of a PK set built without hashes".into())
                    })?,
                }),
                None => None,
            };
            let probed = probe_files(
                &store,
                rewrite,
                &pkset,
                &table_schema,
                &partition_col,
                &value,
                opts,
                &budgets,
                probe_cache.as_ref(),
                index.as_deref(),
            )
            .await?;
            rewrite = probed.keep;
            carried += probed.skipped;
            files_probe_cached = probed.cached;
            files_probed = candidates - probed.cached - probed.index.index_decided;
            index_outcome = probed.index;
        }
    }
    let probe_ms = probe_started.elapsed().as_millis() as u64;
    if index.as_ref().is_some_and(|ix| ix.reads()) {
        index_outcome.removed = rewrite.iter().map(|f| f.path.clone()).collect();
    }
    let removed_keys: Vec<String> = match &cache {
        Some(_) => rewrite
            .iter()
            .map(|f| file_key(&table_url, &f.path))
            .collect(),
        None => Vec::new(),
    };
    let mut writer_keys = match (&index, &cache) {
        (Some(ix), _) => Some(OutputKeys::for_index(
            ix.pool.clone(),
            &table_schema,
            &opts.primary_keys,
        )?),
        (None, Some(cache)) => Some(OutputKeys::for_cache(
            cache.clone(),
            &table_schema,
            &opts.primary_keys,
        )?),
        (None, None) => None,
    };

    // Single writer task per partition: file count and output sizing behave exactly as
    // in the sequential implementation. The channel is unbounded; memory is bounded by
    // the byte-budget permits attached to every message, not by message count.
    let (tx, mut rx) = mpsc::unbounded_channel::<(RecordBatch, BudgetPermit)>();
    let max_row_group_bytes = opts.max_row_group_bytes;
    let writer_pkset = pkset.clone();
    let writer_task = tokio::spawn(async move {
        let mut writer = writer;
        let mut adds = Vec::new();
        while let Some((batch, permit)) = rx.recv().await {
            if let Some(keys) = writer_keys.as_mut() {
                keys.note_write(&writer_pkset, &batch)?;
            }
            writer.write(batch)?;
            // The batch now lives (encoded) in the writer; release its budget.
            drop(permit);

            // Bound resident memory: the writer holds the open file until flushed, so
            // flush on a size threshold instead of once at the end. Each flush yields
            // Add actions and starts a new file.
            let before = adds.len();
            roll_writer(
                &mut writer,
                &mut adds,
                target_file_size,
                max_row_group_bytes,
            )
            .await?;
            if let Some(keys) = writer_keys.as_mut() {
                keys.note_flush(&adds[before..]);
            }
        }
        Ok::<_, Error>((writer, adds, writer_keys))
    });

    // Reader tasks: up to max_parallel_files files stream concurrently (per call AND
    // per process). Each task takes its concurrency permits *inside* the task so
    // spawning never blocks this function.
    //
    // The wait for the per-call file permit has no bound, because files of a large
    // partition queue there for as long as the rewrite takes. After one reader fails,
    // the readers that get a per-call permit later stop instead of reading. Without
    // that, every queued reader would wait the full process-wide bound one after
    // another when a stuck call holds the process-wide file budget.
    let file_sem = Arc::new(Semaphore::new(opts.max_parallel_files.max(1)));
    let reader_failed = Arc::new(AtomicBool::new(false));
    let mut readers = Vec::with_capacity(rewrite.len());
    for f in rewrite {
        let sem = file_sem.clone();
        let failed = reader_failed.clone();
        let store = store.clone();
        let pkset = pkset.clone();
        let schema = table_schema.clone();
        let pcol = partition_col.clone();
        let value = value.clone();
        let opts = opts.clone();
        let budgets = budgets.clone();
        let tx = tx.clone();
        let guard = guard.clone();
        readers.push(tokio::spawn(async move {
            // Local before global, matching the fixed order used for partitions.
            let _local = sem
                .acquire_owned()
                .await
                .map_err(|_| Error::Generic("file semaphore closed".into()))?;
            if failed.load(Ordering::Relaxed) {
                return Ok(None);
            }
            let outcome = async {
                let _global = opts.limits.acquire_file().await?;
                filter_file(
                    store, f, pkset, schema, pcol, value, opts, budgets, tx, guard,
                )
                .await
            }
            .await;
            if outcome.is_err() {
                failed.store(true, Ordering::Relaxed);
            }
            outcome.map(Some)
        }));
    }
    // Drop the parent's sender so the writer task ends when the readers do.
    drop(tx);

    let mut rows_updated = 0usize;
    let mut rows_copied = 0usize;
    let mut skipped: HashSet<u32> = HashSet::new();
    let mut removes: Vec<Action> = Vec::new();
    let mut reader_err: Option<Error> = None;
    for h in readers {
        match h
            .await
            .map_err(|e| Error::Generic(format!("file worker panicked: {e}")))?
        {
            Ok(Some(o)) => {
                rows_updated += o.rows_updated;
                rows_copied += o.rows_copied;
                skipped.extend(o.skipped);
                removes.push(o.remove);
            }
            // Stopped because another reader failed; that reader's error is kept below.
            Ok(None) => {}
            // Keep the first reader error, but keep draining so the writer terminates.
            Err(e) => reader_err = reader_err.or(Some(e)),
        }
    }

    // Writer errors take precedence: when the writer dies, readers fail secondarily on
    // send, and reporting those would mask the root cause.
    let (mut writer, mut adds, mut output_keys) = writer_task
        .await
        .map_err(|e| Error::Generic(format!("writer task panicked: {e}")))??;
    if let Some(e) = reader_err {
        return Err(e);
    }
    if opts.isolate_source_rows {
        let before = adds.len();
        adds.extend(writer.flush().await?);
        if let Some(keys) = output_keys.as_mut() {
            keys.note_flush(&adds[before..]);
        }
    }

    // Source rows are written LAST: an updated row therefore carries the source values,
    // which is exactly `when_matched_update_all`. The ordering is semantic, not
    // stylistic. Each sub-batch's slice is materialised here, inside the worker (so at
    // most `max_parallel_partitions` slices exist at once), and dropped as soon as
    // `write` has copied it into the compressed buffer. Sub-batches are written in
    // batch order and rows in ascending order within each, preserving exactly the row
    // order the eager concat-then-split produced.
    let mut position = 0u32;
    for (b, sel) in source.parts() {
        let rows = sel.len(b.num_rows());
        if rows == 0 {
            continue;
        }
        let start = position;
        position += rows as u32;
        // Written in row slices (zero-copy) rather than one call, so the threshold can
        // be checked *between* slices. The survivor loop above only ever sees survivors,
        // so a batch matching every target row never passes through it; without this a
        // large source produced one oversized file and an unbounded write buffer.
        // Flushing mid-source is order-safe: it closes the current file and opens
        // another, and every source row still lands after every survivor.
        let selected = sel.select_batch(b)?;
        let slice_rows = source_slice_rows(&selected, opts.read_batch_size, max_row_group_bytes);
        let mut offset = 0usize;
        while offset < selected.num_rows() {
            let n = (selected.num_rows() - offset).min(slice_rows);
            let mut slice = selected.slice(offset, n);
            // Per slice, so dropping a guarded row copies one slice, not the batch.
            let first = start + offset as u32;
            if (first..first + n as u32).any(|p| skipped.contains(&p)) {
                let keep: arrow_array::BooleanArray = (first..first + n as u32)
                    .map(|p| Some(!skipped.contains(&p)))
                    .collect();
                slice = filter_record_batch(&slice, &keep)?;
            }
            if let Some(keys) = output_keys.as_mut() {
                keys.note_write(&pkset, &slice)?;
            }
            writer.write(slice)?;
            offset += n;
            let before = adds.len();
            roll_writer(
                &mut writer,
                &mut adds,
                target_file_size,
                max_row_group_bytes,
            )
            .await?;
            if let Some(keys) = output_keys.as_mut() {
                keys.note_flush(&adds[before..]);
            }
        }
    }
    let before = adds.len();
    adds.extend(writer.flush().await?);
    let written_keys = match output_keys {
        Some(mut keys) => {
            keys.note_flush(&adds[before..]);
            if index.is_some() {
                let (entries, fallbacks) = keys.into_entries(partition_col.as_deref());
                index_outcome.entries.extend(entries);
                index_outcome.fallbacks.absorb(fallbacks);
                Vec::new()
            } else {
                keys.into_written(&table_url)
            }
        }
        None => Vec::new(),
    };

    // Every source row is written, but a source row that replaced an existing one is an
    // update, not an insert -- the batch is deduped, so each match consumes exactly one
    // source row. Counting the whole slice here double-counted matches as both.
    let rows_older_than_main = skipped.len();
    let rows_inserted = source
        .rows
        .saturating_sub(rows_updated)
        .saturating_sub(rows_older_than_main);
    let files_added = adds.len();
    let files_removed = removes.len();

    let mut actions: Vec<Action> = removes;
    actions.extend(adds.into_iter().map(Action::Add));

    Ok(PartitionOutcome {
        actions,
        files_added,
        files_removed,
        files_probed,
        files_probe_cached,
        probe_ms,
        rows_updated,
        rows_copied,
        rows_inserted,
        rows_older_than_main,
        null_pk_rows,
        carried,
        removed_keys,
        written_keys,
        index: index_outcome,
    })
}

/// Rows per source write. The row-group cap is checked between writes, so with a cap a
/// source write holds about as many decoded bytes as a survivor batch, and a row group
/// passes the cap by at most that much on either path. Otherwise one `read_batch_size`
/// slice of wide rows goes in one write and closes as one row group, far past the cap.
pub(crate) fn source_slice_rows(
    batch: &RecordBatch,
    read_batch_size: usize,
    max_row_group_bytes: Option<usize>,
) -> usize {
    match max_row_group_bytes {
        Some(cap) if batch.num_rows() > 0 => {
            let bytes_per_row = batch.get_array_memory_size().div_ceil(batch.num_rows());
            let slice_bytes = cap.min(INITIAL_DECODE_ESTIMATE_BYTES);
            batch_rows_for_bytes_per_row(bytes_per_row, slice_bytes, read_batch_size)
        }
        _ => read_batch_size.max(1),
    }
}

/// Close the open file at `target_file_size`, else its row group at `max_row_group_bytes`.
pub(crate) async fn roll_writer(
    writer: &mut StreamingWriter,
    adds: &mut Vec<Add>,
    target_file_size: usize,
    max_row_group_bytes: Option<usize>,
) -> Result<()> {
    if writer.buffer_len() >= target_file_size {
        adds.extend(writer.flush().await?);
    } else if max_row_group_bytes.is_some_and(|cap| writer.in_progress_bytes() >= cap) {
        writer.flush_row_groups()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    // ---- PruneStrategy parsing -------------------------------------------------------

    #[test]
    fn prune_strategy_parses_case_insensitively_and_rejects_unknown() {
        assert_eq!(
            "none".parse::<PruneStrategy>().unwrap(),
            PruneStrategy::None
        );
        assert_eq!(
            "STATS".parse::<PruneStrategy>().unwrap(),
            PruneStrategy::Stats
        );
        assert_eq!(
            "Probe".parse::<PruneStrategy>().unwrap(),
            PruneStrategy::Probe
        );
        assert!("join".parse::<PruneStrategy>().is_err());
        assert_eq!(PruneStrategy::default(), PruneStrategy::Probe);
    }

    // ---- RelaxCache ------------------------------------------------------------------

    #[test]
    fn relax_cache_skips_only_columns_verified_at_the_same_version() {
        let mut cache = RelaxCache::default();
        assert!(!cache.is_verified_clean(7, "a"));

        cache.record_clean(7, vec!["a".to_string(), "b".to_string()]);
        assert!(cache.is_verified_clean(7, "a"));
        assert!(cache.is_verified_clean(7, "b"));
        assert!(!cache.is_verified_clean(7, "c"));

        // A different version drops the memo entirely (an unwitnessed writer may have
        // added null-bearing files), including for previously-clean columns.
        assert!(!cache.is_verified_clean(9, "a"));
        assert!(!cache.is_verified_clean(7, "a"));
    }

    #[test]
    fn relax_cache_advances_only_across_its_own_adjacent_commit() {
        let mut cache = RelaxCache::default();
        cache.record_clean(7, vec!["a".to_string()]);

        // Own commit directly on the verified version: memo follows.
        cache.advance_own_commit(8);
        assert!(cache.is_verified_clean(8, "a"));

        // A jump (delta-rs commit retry slotted another writer's commit underneath):
        // memo stays behind, so the next upsert at 11 rescans.
        cache.advance_own_commit(11);
        assert!(!cache.is_verified_clean(11, "a"));
    }

    #[test]
    fn relax_cache_advance_without_verification_stays_empty() {
        let mut cache = RelaxCache::default();
        cache.advance_own_commit(1);
        assert!(!cache.is_verified_clean(1, "a"));
    }

    // ---- target_file_size resolution -------------------------------------------------

    #[test]
    fn explicit_target_file_size_wins_and_zero_falls_through() {
        assert_eq!(resolve_target_file_size(Some(42), 100), 42);
        assert_eq!(resolve_target_file_size(Some(0), 100), 100);
        assert_eq!(resolve_target_file_size(None, 100), 100);
    }

    // ---- RowSel ----------------------------------------------------------------------

    use arrow_array::Int64Array;
    use arrow_schema::Field as AField;

    fn int_batch(vals: &[i64]) -> RecordBatch {
        RecordBatch::try_new(
            Arc::new(Schema::new(vec![AField::new("v", DataType::Int64, false)])),
            vec![Arc::new(Int64Array::from(vals.to_vec()))],
        )
        .unwrap()
    }

    #[test]
    fn rowsel_all_range_and_indices_are_detected() {
        assert!(matches!(
            RowSel::from_indices(vec![0, 1, 2], 3),
            RowSel::All
        ));
        assert!(matches!(
            RowSel::from_indices(vec![2, 3, 4], 6),
            RowSel::Range { offset: 2, len: 3 }
        ));
        assert!(matches!(
            RowSel::from_indices(vec![0, 2], 3),
            RowSel::Indices(_)
        ));
        assert!(matches!(
            RowSel::from_indices(vec![], 3),
            RowSel::Indices(_)
        ));
    }

    #[test]
    fn rowsel_select_batch_matches_selection() {
        let b = int_batch(&[10, 20, 30, 40]);
        let all = RowSel::from_indices(vec![0, 1, 2, 3], 4)
            .select_batch(&b)
            .unwrap();
        assert_eq!(all.num_rows(), 4);
        let range = RowSel::from_indices(vec![1, 2], 4)
            .select_batch(&b)
            .unwrap();
        let col = range
            .column(0)
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap();
        assert_eq!(col.values(), &[20, 30]);
        let scattered = RowSel::from_indices(vec![0, 3], 4)
            .select_batch(&b)
            .unwrap();
        let col = scattered
            .column(0)
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap();
        assert_eq!(col.values(), &[10, 40]);
    }

    // ---- partition planning ----------------------------------------------------------

    fn part_batch(parts: &[&str]) -> RecordBatch {
        RecordBatch::try_new(
            Arc::new(Schema::new(vec![
                AField::new("p", DataType::Utf8, true),
                AField::new("v", DataType::Int64, false),
            ])),
            vec![
                Arc::new(StringArray::from(parts.to_vec())),
                Arc::new(Int64Array::from(
                    (0..parts.len() as i64).collect::<Vec<_>>(),
                )),
            ],
        )
        .unwrap()
    }

    #[test]
    fn plan_groups_in_first_seen_order_with_correct_rows() {
        let batches = Arc::new(vec![part_batch(&["b", "a", "b"]), part_batch(&["a"])]);
        let groups = plan_partition_sources(&batches, Some("p")).unwrap();
        let names: Vec<_> = groups.iter().map(|(v, _)| v.as_str()).collect();
        assert_eq!(names, vec!["b", "a"]);
        let rows: Vec<_> = groups.iter().map(|(_, s)| s.rows).collect();
        assert_eq!(rows, vec![2, 2]);
    }

    #[test]
    fn plan_unpartitioned_is_one_zero_copy_group() {
        let batches = Arc::new(vec![part_batch(&["x", "y"])]);
        let groups = plan_partition_sources(&batches, None).unwrap();
        assert_eq!(groups.len(), 1);
        assert_eq!(groups[0].0, WHOLE_TABLE);
        assert_eq!(groups[0].1.rows, 2);
        assert!(matches!(groups[0].1.sel[0], (0, RowSel::All)));
    }

    #[test]
    fn plan_rejects_null_partition_values() {
        let b = RecordBatch::try_new(
            Arc::new(Schema::new(vec![AField::new("p", DataType::Utf8, true)])),
            vec![Arc::new(StringArray::from(vec![Some("a"), None]))],
        )
        .unwrap();
        let err = plan_partition_sources(&Arc::new(vec![b]), Some("p")).unwrap_err();
        assert!(err.to_string().contains("NULL"), "{err}");
    }

    #[test]
    fn plan_stores_selections_sparsely_per_contributing_batch() {
        // 3 batches, each contributing to exactly one of 3 partitions: the dense
        // representation would hold 9 selections, the sparse one holds 3.
        let batches = Arc::new(vec![
            part_batch(&["a", "a"]),
            part_batch(&["b"]),
            part_batch(&["c", "c"]),
        ]);
        let groups = plan_partition_sources(&batches, Some("p")).unwrap();
        assert_eq!(groups.len(), 3);
        for (_, source) in &groups {
            assert_eq!(source.sel.len(), 1, "only contributing batches are stored");
        }
        // And the sparse pairs point at the right batches.
        let sel_batches: Vec<usize> = groups.iter().map(|(_, s)| s.sel[0].0).collect();
        assert_eq!(sel_batches, vec![0, 1, 2]);
    }

    #[test]
    fn plan_merges_contiguous_rows_of_one_batch_into_one_selection() {
        let batches = Arc::new(vec![part_batch(&["a", "b", "a", "a"])]);
        let groups = plan_partition_sources(&batches, Some("p")).unwrap();
        let a = &groups[0].1;
        assert_eq!(a.sel.len(), 1, "one (batch, selection) pair per batch");
        assert_eq!(a.rows, 3);
    }

    #[tokio::test]
    async fn budget_permit_tops_up_and_caps_at_capacity() {
        let limits = Arc::new(crate::limits::ProcessLimits::new(1, 1, 1024 * 1024));
        // 512 KiB per-call budget.
        let budgets = Budgets::new(512 * 1024, DEFAULT_MAX_FETCH_BYTES, limits.clone());
        // Pre-acquire a small estimate, then top up to something bigger.
        let mut p = budgets.acquire_bytes(64 * 1024).await.unwrap();
        assert_eq!(p.held_local_kb, 64);
        budgets.top_up(&mut p, 256 * 1024).await.unwrap();
        assert_eq!(p.held_local_kb, 256);
        // Topping up beyond both capacities caps instead of deadlocking.
        budgets.top_up(&mut p, usize::MAX).await.unwrap();
        assert_eq!(p.held_local_kb, 512);
        assert_eq!(p.held_global_kb, 1024);
        // A smaller "total" never shrinks or over-releases.
        budgets.top_up(&mut p, 1).await.unwrap();
        assert_eq!(p.held_local_kb, 512);
        drop(p);
        // Everything was released exactly once: the full budget is available again.
        let q = budgets.acquire_bytes(512 * 1024).await.unwrap();
        assert_eq!(q.held_local_kb, 512);
    }

    #[test]
    fn batch_rows_bounds_decoded_size_by_bytes_per_row() {
        // Narrow rows: read the full cap.
        assert_eq!(
            batch_rows_for_bytes_per_row(100, 4 * 1024 * 1024, 8192),
            8192
        );
        // Wide/compressible rows: shrink the batch so its decoded size stays near target.
        assert_eq!(
            batch_rows_for_bytes_per_row(1024 * 1024, 4 * 1024 * 1024, 8192),
            4
        );
        // Pathologically wide rows never drop below one row.
        assert_eq!(
            batch_rows_for_bytes_per_row(64 * 1024 * 1024, 4 * 1024 * 1024, 8192),
            1
        );
        // No usable metadata falls back to the cap (but at least one row).
        assert_eq!(batch_rows_for_bytes_per_row(0, 4 * 1024 * 1024, 8192), 8192);
        assert_eq!(batch_rows_for_bytes_per_row(0, 4 * 1024 * 1024, 0), 1);
    }

    #[tokio::test]
    async fn concurrent_top_ups_beyond_estimate_do_not_wedge() {
        // Budget fits roughly one grown batch, far less than all readers' grown batches at
        // once. Under the old acquire-while-holding scheme the readers would each pin their
        // estimate and none could grow -- a permanent wedge. Release-and-reacquire makes
        // them serialize instead, so every reader completes.
        let limits = Arc::new(crate::limits::ProcessLimits::new(1, 1, 100 * 1024));
        // 100 KiB per-call budget.
        let budgets = Budgets::new(100 * 1024, DEFAULT_MAX_FETCH_BYTES, limits);
        let tasks: Vec<_> = (0..8)
            .map(|_| {
                let budgets = budgets.clone();
                tokio::spawn(async move {
                    // Reserve a small estimate, then "decode" a batch far larger than it.
                    let mut p = budgets.acquire_bytes(4 * 1024).await.unwrap();
                    budgets.top_up(&mut p, 80 * 1024).await.unwrap();
                    // Hold the grown permit briefly, as a reader does before it sends.
                    tokio::task::yield_now().await;
                    drop(p);
                })
            })
            .collect();
        let run = async {
            for t in tasks {
                t.await.unwrap();
            }
        };
        tokio::time::timeout(std::time::Duration::from_secs(10), run)
            .await
            .expect("readers wedged topping up past their estimate");
        // Budget fully released: the whole capacity is available again.
        let all = budgets.acquire_bytes(100 * 1024).await.unwrap();
        assert_eq!(all.held_local_kb, 100);
    }

    #[test]
    fn plan_rejects_missing_partition_column() {
        let batches = Arc::new(vec![int_batch(&[1])]);
        let err = plan_partition_sources(&batches, Some("p")).unwrap_err();
        assert!(matches!(err, Error::SchemaMismatch(_)), "{err}");
    }

    // ---- small files ------------------------------------------------------------------

    #[tokio::test]
    async fn a_reader_of_every_column_fetches_a_larger_file_in_one_request() {
        // 20,000 uncompressed int64 values: about 160 KB, over the 64 KiB footer read.
        let batch = int_batch(&(0..20_000).collect::<Vec<i64>>());
        let mut encoded = Vec::new();
        let mut writer =
            parquet::arrow::ArrowWriter::try_new(&mut encoded, batch.schema(), None).unwrap();
        writer.write(&batch).unwrap();
        writer.close().unwrap();
        assert!(encoded.len() > FOOTER_SIZE_HINT);
        let store: Arc<dyn ObjectStore> = Arc::new(object_store::memory::InMemory::new());
        let file = TargetFile {
            size: encoded.len() as u64,
            ..target_file(None)
        };
        object_store::ObjectStoreExt::put(
            store.as_ref(),
            &Path::from(file.path.as_str()),
            encoded.into(),
        )
        .await
        .unwrap();
        let budgets = |fetch: usize| {
            Budgets::new(
                1 << 20,
                fetch,
                Arc::new(ProcessLimits::with_fetch(1, 1, 1 << 20, 64 << 20)),
            )
        };
        // (read, fetch cap, whole-file read expected)
        let cases = [
            (FileRead::Columns, 8 << 20, false),
            (FileRead::AllColumns, 8 << 20, true),
            // A file over the fetch cap is read by ranges, as before.
            (FileRead::AllColumns, 100 * 1024, false),
        ];
        for (read, cap, whole) in cases {
            let (builder, fetch) = open_builder(&store, &file, &budgets(cap), read)
                .await
                .unwrap();
            assert_eq!(fetch.is_some(), whole, "{read:?}, cap {cap}");
            assert_eq!(builder.metadata().file_metadata().num_rows(), 20_000);
        }
    }

    #[tokio::test]
    async fn a_small_file_is_fetched_only_under_its_fetch_permit() {
        let batch = int_batch(&[1, 2, 3]);
        let mut encoded = Vec::new();
        let mut writer =
            parquet::arrow::ArrowWriter::try_new(&mut encoded, batch.schema(), None).unwrap();
        writer.write(&batch).unwrap();
        writer.close().unwrap();
        let store: Arc<dyn ObjectStore> = Arc::new(object_store::memory::InMemory::new());
        let file = TargetFile {
            size: encoded.len() as u64,
            ..target_file(None)
        };
        object_store::ObjectStoreExt::put(
            store.as_ref(),
            &Path::from(file.path.as_str()),
            encoded.into(),
        )
        .await
        .unwrap();
        let limits = Arc::new(ProcessLimits::with_fetch(1, 1, 1 << 20, 1 << 20));
        let budgets = Budgets::new(1 << 20, 8 * 1024, limits);

        let whole_budget = budgets.acquire_fetch(usize::MAX).await.unwrap();
        let blocked = tokio::time::timeout(
            std::time::Duration::from_millis(50),
            open_builder(&store, &file, &budgets, FileRead::Columns),
        )
        .await;
        assert!(blocked.is_err(), "the open must wait for the fetch budget");

        drop(whole_budget);
        let (builder, fetch) = open_builder(&store, &file, &budgets, FileRead::Columns)
            .await
            .unwrap();
        assert!(fetch.is_some(), "the reader holds the permit for the file");
        assert_eq!(builder.metadata().file_metadata().num_rows(), 3);
    }

    // ---- stats-based pruning ---------------------------------------------------------

    fn target_file(stats: Option<&str>) -> TargetFile {
        TargetFile {
            path: "part-0.parquet".into(),
            size: 1,
            stats: stats.map(|s| s.to_string()),
            remove: Remove::default(),
            metadata: None,
            num_records: None,
            index: IndexDecision::Undecided,
        }
    }

    fn pk() -> Vec<String> {
        vec!["id".to_string()]
    }

    #[test]
    fn file_without_stats_is_never_pruned() {
        let range = (Value::String("a".into()), Value::String("z".into()));
        assert!(!file_cannot_match(&target_file(None), &pk(), Some(&range)));
    }

    #[test]
    fn disjoint_minmax_range_is_pruned_overlap_is_not() {
        let stats = r#"{"numRecords": 5, "minValues": {"id": "a"}, "maxValues": {"id": "c"}}"#;
        let f = target_file(Some(stats));
        let disjoint = (Value::String("d".into()), Value::String("f".into()));
        assert!(file_cannot_match(&f, &pk(), Some(&disjoint)));
        let overlap = (Value::String("b".into()), Value::String("f".into()));
        assert!(!file_cannot_match(&f, &pk(), Some(&overlap)));
        // No source range at all: cannot prove anything.
        assert!(!file_cannot_match(&f, &pk(), None));
    }

    #[test]
    fn all_null_pk_column_is_an_exact_negative() {
        // PK column added by schema evolution after this file was written: every row
        // reads NULL, and SQL NULL never matches.
        let stats = r#"{"numRecords": 7, "nullCount": {"id": 7}}"#;
        let f = target_file(Some(stats));
        let range = (Value::String("a".into()), Value::String("z".into()));
        assert!(file_cannot_match(&f, &pk(), Some(&range)));
        // Partially-null PK column proves nothing.
        let stats = r#"{"numRecords": 7, "nullCount": {"id": 6}}"#;
        assert!(!file_cannot_match(
            &target_file(Some(stats)),
            &pk(),
            Some(&range)
        ));
    }

    #[test]
    fn empty_file_is_pruned_and_malformed_stats_are_kept() {
        let range = (Value::String("a".into()), Value::String("z".into()));
        let empty = target_file(Some(r#"{"numRecords": 0}"#));
        assert!(file_cannot_match(&empty, &pk(), Some(&range)));
        let broken = target_file(Some("not json"));
        assert!(!file_cannot_match(&broken, &pk(), Some(&range)));
    }

    #[test]
    fn numeric_stats_compare_numerically_not_lexically() {
        let stats = r#"{"numRecords": 2, "minValues": {"id": 9}, "maxValues": {"id": 11}}"#;
        let f = target_file(Some(stats));
        // Lexically "11" < "9"; numerically the file range [9, 11] overlaps [10, 10].
        let range = (Value::Number(10.into()), Value::Number(10.into()));
        assert!(!file_cannot_match(&f, &pk(), Some(&range)));
        let range = (Value::Number(12.into()), Value::Number(20.into()));
        assert!(file_cannot_match(&f, &pk(), Some(&range)));
    }

    #[test]
    fn prune_by_pk_stats_partitions_files() {
        let range = (Value::String("a".into()), Value::String("b".into()));
        let keep = target_file(Some(
            r#"{"numRecords": 5, "minValues": {"id": "a"}, "maxValues": {"id": "z"}}"#,
        ));
        let skip = target_file(Some(
            r#"{"numRecords": 5, "minValues": {"id": "x"}, "maxValues": {"id": "z"}}"#,
        ));
        let (rewrite, carried) = prune_by_pk_stats(vec![keep, skip], Some(&range), &pk());
        assert_eq!(rewrite.len(), 1);
        assert_eq!(carried, 1);
    }

    // ---- source PK range across chunks ----------------------------------------------

    #[test]
    fn source_pk_range_spans_all_selected_chunks() {
        let batches = Arc::new(vec![part_batch(&["a", "a"]), part_batch(&["a"])]);
        let source = PartitionSource {
            batches: batches.clone(),
            sel: vec![(0, RowSel::All), (1, RowSel::All)],
            rows: 3,
        };
        // Column 1 is v: [0, 1] and [0].
        let (mn, mx) = source_pk_range(&source, 1).unwrap().unwrap();
        assert_eq!(mn, Value::Number(0.into()));
        assert_eq!(mx, Value::Number(1.into()));
    }

    // ---- partition column re-adding --------------------------------------------------

    #[test]
    fn add_partition_column_appends_constant_column() {
        let b = int_batch(&[1, 2]);
        let out = add_partition_column(&b, "p", "2026-01-01").unwrap();
        assert_eq!(out.num_columns(), 2);
        let col = out
            .column_by_name("p")
            .unwrap()
            .as_any()
            .downcast_ref::<StringArray>()
            .unwrap();
        assert_eq!(col.value(0), "2026-01-01");
        assert_eq!(col.value(1), "2026-01-01");
    }

    // ---- footprint estimation --------------------------------------------------------

    #[test]
    fn source_footprint_counts_pk_columns_only_once() {
        let schema: SchemaRef = Arc::new(Schema::new(vec![
            AField::new("p", DataType::Utf8, true),
            AField::new("v", DataType::Int64, false),
        ]));
        let b = part_batch(&["a", "b"]);
        let fp =
            source_footprint(std::slice::from_ref(&b), &schema, &["v".to_string()], &[]).unwrap();
        assert_eq!(fp.source_bytes, b.get_array_memory_size());
        assert!(fp.pk_set_bytes >= b.column(1).get_array_memory_size());
        let guarded = source_footprint(
            std::slice::from_ref(&b),
            &schema,
            &["v".to_string()],
            &["p".to_string()],
        )
        .unwrap();
        assert!(
            guarded.pk_set_bytes >= fp.pk_set_bytes * 2,
            "the order guard's map is counted"
        );
        // Unknown PK column errors.
        assert!(source_footprint(&[b], &schema, &["nope".to_string()], &[]).is_err());
    }

    // ---- partition file index --------------------------------------------------------

    use arrow_array::{ArrayRef, Date32Array, Float64Array};
    use deltalake::kernel::{DataType as KernelType, StructField};
    use deltalake::operations::create::CreateBuilder;
    use deltalake::writer::DeltaWriter;

    fn scans() -> usize {
        SNAPSHOT_SCANS.with(|c| c.get())
    }

    fn arrow_type(t: &KernelType) -> DataType {
        match t {
            t if *t == KernelType::STRING => DataType::Utf8,
            t if *t == KernelType::LONG => DataType::Int64,
            t if *t == KernelType::DATE => DataType::Date32,
            t if *t == KernelType::DOUBLE => DataType::Float64,
            other => panic!("no fixture mapping for {other:?}"),
        }
    }

    fn fixture_schema(ptype: Option<&KernelType>) -> SchemaRef {
        let mut fields = vec![
            AField::new("pk", DataType::Utf8, false),
            AField::new("v", DataType::Int64, true),
        ];
        if let Some(t) = ptype {
            fields.push(AField::new("p", arrow_type(t), true));
        }
        Arc::new(Schema::new(fields))
    }

    fn fixture_rows(
        schema: &SchemaRef,
        tag: &str,
        parts: Option<ArrayRef>,
        n: usize,
    ) -> RecordBatch {
        let pks: Vec<String> = (0..n).map(|i| format!("{tag}-{i}")).collect();
        let mut cols: Vec<ArrayRef> = vec![
            Arc::new(StringArray::from(pks)),
            Arc::new(Int64Array::from((0..n as i64).collect::<Vec<_>>())),
        ];
        cols.extend(parts);
        RecordBatch::try_new(schema.clone(), cols).unwrap()
    }

    /// A table with one file per distinct partition value per commit, so partitions
    /// listed in several commits hold several live files.
    async fn fixture_table(
        dir: &std::path::Path,
        ptype: Option<KernelType>,
        commits: Vec<ArrayRef>,
    ) -> DeltaTable {
        let mut create = CreateBuilder::new()
            .with_location(dir.to_str().unwrap())
            .with_columns(vec![
                StructField::new("pk", KernelType::STRING, false),
                StructField::new("v", KernelType::LONG, true),
            ]);
        if let Some(t) = &ptype {
            create = create
                .with_columns(vec![StructField::new("p", t.clone(), true)])
                .with_partition_columns(vec!["p".to_string()]);
        }
        let mut table = create.await.unwrap();
        let schema = fixture_schema(ptype.as_ref());
        for (c, parts) in commits.into_iter().enumerate() {
            let n = parts.len();
            let p = ptype.is_some().then_some(parts);
            let mut w = RecordBatchWriter::for_table(&table).unwrap();
            w.write(fixture_rows(&schema, &format!("c{c}"), p, n))
                .await
                .unwrap();
            w.flush_and_commit(&mut table).await.unwrap();
        }
        table
    }

    /// Update the given commit-0 rows through `upsert`, so the table carries tombstoned
    /// files that the listing must not return.
    async fn tombstone_rows(
        table: &mut DeltaTable,
        ptype: Option<&KernelType>,
        commit0: &ArrayRef,
        rows: &[u32],
    ) {
        let schema = fixture_schema(ptype);
        let pks: Vec<String> = rows.iter().map(|i| format!("c0-{i}")).collect();
        let mut cols: Vec<ArrayRef> = vec![
            Arc::new(StringArray::from(pks)),
            Arc::new(Int64Array::from(vec![-1; rows.len()])),
        ];
        if ptype.is_some() {
            cols.push(take(commit0.as_ref(), &UInt32Array::from(rows.to_vec()), None).unwrap());
        }
        let stats = upsert(
            table,
            vec![RecordBatch::try_new(schema.clone(), cols).unwrap()],
            schema,
            UpsertOptions {
                primary_keys: vec!["pk".to_string()],
                ..Default::default()
            },
        )
        .await
        .unwrap();
        assert_eq!(stats.rows_updated, rows.len());
        assert!(stats.files_removed > 0);
        table.load().await.unwrap();
    }

    type Fingerprint = Vec<(String, u64, Option<String>, String)>;

    fn fingerprint(files: &[TargetFile]) -> Fingerprint {
        files
            .iter()
            .map(|f| {
                (
                    f.path.clone(),
                    f.size,
                    f.stats.clone(),
                    f.remove.path.clone(),
                )
            })
            .collect()
    }

    /// The index must return, for every lookup value, exactly the files (in order) the
    /// per-partition filter returns, using `expected_scans` passes over the snapshot.
    async fn assert_index_matches_filter(
        table: &DeltaTable,
        col: Option<&str>,
        lookups: &[&str],
        expected_scans: usize,
    ) -> Vec<Fingerprint> {
        let before = scans();
        let indexed = list_files_by_partition(table, col, lookups).await.unwrap();
        assert_eq!(scans() - before, expected_scans, "snapshot passes");
        assert_eq!(indexed.len(), lookups.len());
        let mut out = Vec::new();
        for (value, got) in lookups.iter().zip(&indexed) {
            let want = list_partition_files(table, col, value).await.unwrap();
            assert_eq!(fingerprint(got), fingerprint(&want), "partition {value:?}");
            out.push(fingerprint(got));
        }
        out
    }

    fn strs(v: &[Option<&str>]) -> ArrayRef {
        Arc::new(StringArray::from(v.to_vec()))
    }

    #[tokio::test]
    async fn partition_index_matches_filter_for_encoded_and_null_string_values() {
        let dir = tempfile::tempdir().unwrap();
        let first = [
            Some("a"),
            Some("a b"),
            Some("a/b"),
            Some("100%"),
            Some("x=y"),
            Some("é"),
            Some("#?&"),
            Some("it's"),
            Some("A"),
            None,
        ];
        let commit0 = strs(&first);
        let mut table = fixture_table(
            dir.path(),
            Some(KernelType::STRING),
            vec![commit0.clone(), strs(&[Some("a"), Some("100%"), None])],
        )
        .await;
        tombstone_rows(&mut table, Some(&KernelType::STRING), &commit0, &[0, 2, 5]).await;

        let lookups = [
            "a", "a b", "a/b", "100%", "x=y", "é", "#?&", "it's", "A", "", "zzz", "a ", "a%2Fb",
        ];
        let got = assert_index_matches_filter(&table, Some("p"), &lookups, 1).await;
        let count = |v: &str| got[lookups.iter().position(|l| *l == v).unwrap()].len();
        // Commit 1 added a second file to "a"; the tombstoned commit-0 file is gone and its
        // rewrite is live.
        assert_eq!(count("a"), 2);
        assert_eq!(count("zzz"), 0);
        assert_eq!(count("a%2Fb"), 0);
        assert_eq!(count("a/b"), 1);
        // The empty string parses to NULL, which the filter turns into `p IS NULL`.
        assert_eq!(count(""), 2);
    }

    #[tokio::test]
    async fn partition_index_matches_filter_for_typed_partition_columns() {
        let dir = tempfile::tempdir().unwrap();
        let longs = |v: &[Option<i64>]| -> ArrayRef { Arc::new(Int64Array::from(v.to_vec())) };
        let commit0 = longs(&[Some(1), Some(2), Some(7), Some(-3), None]);
        let mut table = fixture_table(
            dir.path(),
            Some(KernelType::LONG),
            vec![commit0.clone(), longs(&[Some(7), None])],
        )
        .await;
        tombstone_rows(&mut table, Some(&KernelType::LONG), &commit0, &[1, 2]).await;
        // "07" and "+7" parse to the same long as "7": each gets the same files.
        let lookups = ["1", "2", "7", "07", "+7", "-3", "", "99"];
        let got = assert_index_matches_filter(&table, Some("p"), &lookups, 1).await;
        assert_eq!(got[2].len(), 2);
        assert_eq!(got[2], got[3]);
        assert_eq!(got[6].len(), 2);

        // A value the column type cannot parse: the filter raises, and so does the index.
        assert!(list_files_by_partition(&table, Some("p"), &["7", "x"])
            .await
            .is_err());
        assert!(list_partition_files(&table, Some("p"), "x").await.is_err());

        let dir = tempfile::tempdir().unwrap();
        let dates = |v: &[Option<i32>]| -> ArrayRef { Arc::new(Date32Array::from(v.to_vec())) };
        let table = fixture_table(
            dir.path(),
            Some(KernelType::DATE),
            vec![
                dates(&[Some(19723), Some(19724), None]),
                dates(&[Some(19724)]),
            ],
        )
        .await;
        let lookups = ["2024-01-01", "2024-01-02", "", "2023-12-31"];
        let got = assert_index_matches_filter(&table, Some("p"), &lookups, 1).await;
        assert_eq!(got[1].len(), 2);
    }

    #[tokio::test]
    async fn partition_index_falls_back_to_the_filter_for_float_columns() {
        let dir = tempfile::tempdir().unwrap();
        let doubles = |v: &[Option<f64>]| -> ArrayRef { Arc::new(Float64Array::from(v.to_vec())) };
        let table = fixture_table(
            dir.path(),
            Some(KernelType::DOUBLE),
            vec![doubles(&[Some(0.5), Some(1.0), None])],
        )
        .await;
        let lookups = ["0.5", "1", "1.0", ""];
        assert_index_matches_filter(&table, Some("p"), &lookups, lookups.len()).await;
    }

    #[tokio::test]
    async fn partition_index_matches_filter_for_unpartitioned_tables() {
        let dir = tempfile::tempdir().unwrap();
        let dummy = || -> ArrayRef { Arc::new(StringArray::from(vec!["-"; 3])) };
        let mut table = fixture_table(dir.path(), None, vec![dummy(), dummy()]).await;
        tombstone_rows(&mut table, None, &dummy(), &[0]).await;
        let got = assert_index_matches_filter(&table, None, &[WHOLE_TABLE], 1).await;
        assert_eq!(got[0].len(), 2);
    }

    fn many_parts(n: usize, step: usize) -> ArrayRef {
        let v: Vec<String> = (0..n).step_by(step).map(|i| format!("p{i:04}")).collect();
        Arc::new(StringArray::from(v))
    }

    #[tokio::test]
    async fn partition_index_matches_filter_across_many_partitions() {
        let dir = tempfile::tempdir().unwrap();
        let commit0 = many_parts(300, 1);
        let mut table = fixture_table(
            dir.path(),
            Some(KernelType::STRING),
            vec![commit0.clone(), many_parts(300, 7)],
        )
        .await;
        let rows: Vec<u32> = (0..300).step_by(11).collect();
        tombstone_rows(&mut table, Some(&KernelType::STRING), &commit0, &rows).await;
        let mut values: Vec<String> = (0..300).map(|i| format!("p{i:04}")).collect();
        values.push("p9999".to_string());
        let lookups: Vec<&str> = values.iter().map(String::as_str).collect();
        let got = assert_index_matches_filter(&table, Some("p"), &lookups, 1).await;
        assert_eq!(
            got.iter().map(Vec::len).sum::<usize>(),
            300 + 300_usize.div_ceil(7)
        );
    }

    #[tokio::test]
    async fn upsert_planning_passes_over_the_snapshot_once_whatever_it_touches() {
        let dir = tempfile::tempdir().unwrap();
        let mut table = fixture_table(
            dir.path(),
            Some(KernelType::STRING),
            vec![many_parts(200, 1)],
        )
        .await;
        let schema = fixture_schema(Some(&KernelType::STRING));
        for touched in [1usize, 100] {
            let parts = many_parts(touched, 1);
            let before = scans();
            let stats = upsert(
                &table,
                vec![fixture_rows(
                    &schema,
                    &format!("new{touched}"),
                    Some(parts),
                    touched,
                )],
                schema.clone(),
                UpsertOptions {
                    primary_keys: vec!["pk".to_string()],
                    ..Default::default()
                },
            )
            .await
            .unwrap();
            assert_eq!(stats.partitions_touched, touched);
            assert_eq!(scans() - before, 1, "touched {touched} partitions");
            table.load().await.unwrap();
        }
    }
}
