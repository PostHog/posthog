//! Matching keys across partitions ([`UpsertOptions::match_across_partitions`]).
//!
//! By default a row's identity is its primary key AND its partition, so a key whose
//! partition value changes is inserted into the new partition and the old row stays. With
//! the option, identity is the key alone: a source row replaces the stored row of its key
//! in any partition and is written to the partition its own partition value names. That
//! is a delta-rs MERGE whose predicate names the key columns only, with
//! `when_matched_update_all` and `when_not_matched_insert_all`, with one difference: when
//! the table already holds one key in two partitions (as partition-scoped upserts can
//! leave it), MERGE turns both stored rows into copies of the source row, while this
//! removes both and writes the source row once.
//!
//! One set of every source key serves all partition workers, and the candidates are the
//! live files of every partition, resolved as in a partition-scoped upsert (stats, probe
//! cache, PK index, probe) against that set. A partition with no source rows that holds a
//! matched key is rewritten without it and gets no new rows. Without the index, this reads
//! the key columns of every live file of the table that stats cannot rule out.
//!
//! A NULL partition value cannot be written back by the rewrite, so a NULL-partition file
//! that stats cannot rule out makes the upsert fail as unsupported.
//!
//! The commit names only the partitions it writes, and the conflict check of this delta-rs
//! build (no DataFusion) does not see a concurrent add in another partition: two calls
//! could each insert one new key into different partitions. So [`commit`] commits with no
//! retry of its own and, when another commit landed first, checks what changed since the
//! snapshot the upsert planned on. It plans again (`Error::Conflict`) only when the change
//! can alter the result: a file this upsert rewrites is gone, or a new file holds a key of
//! the batch. Otherwise it commits the same actions on the new version.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use arrow_array::RecordBatch;
use arrow_schema::SchemaRef;
use deltalake::kernel::Action;
use deltalake::table::state::DeltaTableState;
use deltalake::DeltaTable;
use futures::TryStreamExt;
use serde_json::Value;
use tracing::debug;

use super::{
    commit_partition_overwrite, file_cannot_match, note_snapshot_scan, probe_file, source_pk_range,
    source_pkset, target_file, Budgets, Committed, PartitionSource, PartitionWork, PruneStrategy,
    RowSel, TargetFile, UpsertOptions, UpsertStats,
};
use crate::errors::{Error, Result};
use crate::pkindex::resolve::IndexDecision;
use crate::pkset::PkSet;

/// Whether the option changes anything: the table is partitioned and the key does not
/// hold the partition column (which already ties a key to one partition).
pub(super) fn applies(opts: &UpsertOptions, partition_col: Option<&str>) -> bool {
    opts.match_across_partitions
        && partition_col.is_some_and(|col| !opts.primary_keys.iter().any(|k| k == col))
}

/// Refuse option combinations the cross-partition upsert does not support. Runs before
/// anything is written.
pub(super) fn check_options(opts: &UpsertOptions, partition_columns: &[String]) -> Result<()> {
    if applies(opts, partition_columns.first().map(String::as_str))
        && !opts.order_columns.is_empty()
    {
        return Err(Error::Unsupported(
            "match_across_partitions does not support order_columns".into(),
        ));
    }
    Ok(())
}

/// The state of one upsert that matches across partitions.
pub(super) struct CrossPartition {
    /// Every source key, shared by every partition worker; it counts the keys it matches.
    pub(super) pkset: Arc<PkSet>,
    /// Min/max of the first key column over the whole source, for stats pruning.
    pub(super) source_range: Option<(Value, Value)>,
    batches: Arc<Vec<RecordBatch>>,
    source_partitions: usize,
    /// Files carried over without a worker: those of the NULL partition and of the
    /// partitions [`Self::drop_settled`] dropped.
    carried: usize,
}

impl CrossPartition {
    /// Build the set of every source key. A key twice anywhere in the batch, in one
    /// partition or two, is an error.
    pub(super) fn build(
        batches: &Arc<Vec<RecordBatch>>,
        table_schema: &SchemaRef,
        primary_keys: &[String],
        pk0_idx: Option<usize>,
    ) -> Result<Self> {
        let whole = PartitionSource {
            batches: batches.clone(),
            sel: (0..batches.len()).map(|bi| (bi, RowSel::All)).collect(),
            rows: batches.iter().map(RecordBatch::num_rows).sum(),
        };
        let (mut pkset, duplicates) = source_pkset(&whole, table_schema, primary_keys, true)?;
        if duplicates > 0 {
            return Err(Error::Generic(format!(
                "source batch contains {duplicates} duplicate primary-key tuple(s) across \
                 partitions; the batch must be deduped keep-last before upsert"
            )));
        }
        pkset.track_matches();
        let source_range = match pk0_idx {
            Some(idx) => source_pk_range(&whole, idx)?,
            None => None,
        };
        Ok(Self {
            pkset: Arc::new(pkset),
            source_range,
            batches: batches.clone(),
            source_partitions: 0,
            carried: 0,
        })
    }

    /// Append to `planned` (the source partitions with their files) every other partition
    /// that holds a live file, with no source rows, in the snapshot's order. A file
    /// belongs to the partition its raw Add partition value names, which is also the
    /// value its surviving rows are written back with.
    pub(super) async fn add_other_partitions(
        &mut self,
        table: &DeltaTable,
        partition_col: &str,
        planned: &mut Vec<(String, PartitionSource, Vec<TargetFile>)>,
        opts: &UpsertOptions,
    ) -> Result<()> {
        self.source_partitions = planned.len();
        let listed: HashSet<String> = planned
            .iter()
            .flat_map(|(_, _, files)| files.iter().map(|f| f.path.clone()))
            .collect();
        let mut slots: HashMap<String, usize> = HashMap::new();
        let mut null_files: Vec<TargetFile> = Vec::new();
        note_snapshot_scan();
        let mut views = table.get_active_add_actions_by_partitions(&[]);
        while let Some(view) = views.try_next().await? {
            let f = target_file(&view);
            if listed.contains(&f.path) {
                continue;
            }
            let value = f
                .remove
                .partition_values
                .as_ref()
                .and_then(|values| values.get(partition_col).cloned().flatten())
                .filter(|v| !v.is_empty());
            let Some(value) = value else {
                null_files.push(f);
                continue;
            };
            let slot = match slots.get(&value) {
                Some(&slot) => slot,
                None => {
                    slots.insert(value.clone(), planned.len());
                    planned.push((value, self.empty_source(), Vec::new()));
                    planned.len() - 1
                }
            };
            planned[slot].2.push(f);
        }

        let stats_prune = opts.prune_strategy != PruneStrategy::None;
        if let Some(f) = null_files.iter().find(|f| {
            !stats_prune || !file_cannot_match(f, &opts.primary_keys, self.source_range.as_ref())
        }) {
            return Err(Error::Unsupported(format!(
                "match_across_partitions cannot rewrite '{}': its partition value is NULL",
                f.path
            )));
        }
        self.carried += null_files.len();
        Ok(())
    }

    fn empty_source(&self) -> PartitionSource {
        PartitionSource {
            batches: self.batches.clone(),
            sel: Vec::new(),
            rows: 0,
        }
    }

    /// Drop the partitions without source rows whose every candidate file is already
    /// proven match-free (by stats, the probe cache, or in mode `On` the index), so they
    /// get no worker. `trust_index` is false in `Shadow`, which probes index decisions.
    pub(super) fn drop_settled(&mut self, work: &mut Vec<PartitionWork>, trust_index: bool) {
        let nothing_matches = self.pkset.is_empty();
        let mut carried = 0;
        work.retain(|w| {
            let may_match = |f: &TargetFile| match f.index {
                IndexDecision::Cache { hit } => hit,
                IndexDecision::Index { hit } => hit || !trust_index,
                IndexDecision::Undecided | IndexDecision::Unknown(_) => true,
            };
            if w.source.rows > 0 || (!nothing_matches && w.rewrite.iter().any(may_match)) {
                return true;
            }
            carried += w.carried + w.rewrite.len();
            false
        });
        self.carried += carried;
    }

    /// Fix the counters the partition workers cannot know: each saw only its own matches
    /// against one shared set.
    pub(super) fn finish(&self, stats: &mut UpsertStats) {
        stats.rows_inserted = stats.source_rows.saturating_sub(self.pkset.matched_keys());
        stats.null_pk_rows = self.pkset.null_pk_rows;
        stats.partitions_touched = self.source_partitions + stats.partitions_matched_only;
        stats.files_carried_over += self.carried;
    }
}

/// Live files of `table`'s loaded snapshot, by decoded path.
async fn live_files(table: &DeltaTable) -> Result<HashMap<String, TargetFile>> {
    let mut out = HashMap::new();
    let mut views = table.get_active_add_actions_by_partitions(&[]);
    while let Some(view) = views.try_next().await? {
        let f = target_file(&view);
        out.insert(f.path.clone(), f);
    }
    Ok(out)
}

/// Commit a cross-partition rewrite planned on `snapshot` (see the module docs). Each
/// attempt commits with no retry inside delta-rs; when another commit landed first, the
/// table is reloaded and compared with the planned snapshot:
///
/// - schema, partitioning or protocol changed: `Error::Unsupported`, as for a
///   partition-scoped upsert;
/// - a file this upsert removes is no longer live: `Error::Conflict` (plan again);
/// - a new live file may hold a key of the batch (Add stats on the first key column
///   cannot rule it out and its key column holds one): `Error::Conflict`;
/// - otherwise the same actions are committed on the new version.
#[allow(clippy::too_many_arguments)]
pub(super) async fn commit(
    table: &DeltaTable,
    snapshot: &DeltaTableState,
    actions: Vec<Action>,
    partition_columns: &[String],
    opts: &UpsertOptions,
    pkset: &PkSet,
    source_range: Option<&(Value, Value)>,
    table_schema: &SchemaRef,
    budgets: &Budgets,
) -> Result<Committed> {
    let removed: HashSet<String> = actions
        .iter()
        .filter_map(|a| match a {
            Action::Remove(r) => Some(r.path.clone()),
            _ => None,
        })
        .collect();
    let partition_col = partition_columns.first().cloned();
    let store = table.object_store();
    let mut base: DeltaTableState = snapshot.clone();
    let mut base_live: Option<HashSet<String>> = None;
    let mut attempt = 0usize;
    loop {
        match commit_partition_overwrite(
            table,
            &base,
            actions.clone(),
            partition_columns,
            0,
            opts.commit_metadata.clone(),
        )
        .await
        {
            Err(Error::Conflict(e)) if attempt < opts.commit_max_retries => {
                debug!(attempt, error = %e, "cross-partition commit lost a race; checking the winners");
            }
            other => return other,
        }
        attempt += 1;

        let planned = match base_live.take() {
            Some(live) => live,
            None => {
                let mut at_base = table.clone();
                at_base.state = Some(base.clone());
                live_files(&at_base).await?.into_keys().collect()
            }
        };
        let mut latest = table.clone();
        latest.update_incremental(None).await?;
        let now = latest.snapshot()?.clone();
        if now.metadata() != base.metadata() || now.protocol() != base.protocol() {
            return Err(Error::Unsupported(
                "a concurrent commit changed the table's metadata or protocol".into(),
            ));
        }
        let live_now = live_files(&latest).await?;
        if let Some(gone) = removed.iter().find(|p| !live_now.contains_key(*p)) {
            return Err(Error::Conflict(format!(
                "a concurrent commit removed {gone}, which this upsert rewrites"
            )));
        }
        for (path, f) in &live_now {
            if planned.contains(path) || file_cannot_match(f, &opts.primary_keys, source_range) {
                continue;
            }
            let (hit, _, _) = probe_file(
                &store,
                f,
                pkset,
                table_schema,
                &partition_col,
                "",
                opts,
                budgets,
                None,
            )
            .await?;
            if hit {
                return Err(Error::Conflict(format!(
                    "a concurrent commit added {path}, which holds a key of this batch"
                )));
            }
        }
        base = now;
        base_live = Some(live_now.into_keys().collect());
    }
}
