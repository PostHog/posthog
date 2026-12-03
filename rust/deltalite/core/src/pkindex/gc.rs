//! Garbage collection of index segments.
//!
//! A segment is needed only while a live data file names it. Upserts and compactions
//! remove files, and a failed attempt leaves a segment that no commit ever named, so
//! segments pile up unless something deletes them. A writer PUTs its segment before its
//! commit, so a segment that no live file names may still belong to a commit in flight:
//! [`pk_index_gc`] deletes it only once it is older than `min_age`.

use std::collections::HashSet;
use std::time::Duration;

use deltalake::{DeltaTable, ObjectStore};
use futures::{StreamExt, TryStreamExt};
use object_store::path::Path;
use object_store::{ObjectMeta, ObjectStoreExt};
use tracing::{info, warn};

use super::naming::{parse_data_file, parse_segment_path, SegmentId};
use super::INDEX_DIR;
use crate::errors::{Error, Result};

/// Segment deletes in flight at once.
const DELETE_CONCURRENCY: usize = 16;

/// What one GC run found and did. With `dry_run`, `deleted` and `bytes_deleted` are what
/// it would delete.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GcStats {
    /// Objects under the index directory.
    pub listed: usize,
    /// Segments a live file names; always kept.
    pub referenced: usize,
    pub deleted: usize,
    /// Unreferenced segments younger than `min_age`: a commit may still name them.
    pub kept_young: usize,
    /// Objects that are not v1 segments (another format version, foreign files).
    pub kept_unknown: usize,
    pub bytes_deleted: u64,
    /// Deletes that failed; the next run tries again.
    pub errors: usize,
}

/// Delete the segments of `table`'s loaded snapshot that no live file names and that
/// are older than `min_age`. Only `v1/<segment>.dpki` objects are ever deleted.
pub async fn pk_index_gc(table: &DeltaTable, min_age: Duration, dry_run: bool) -> Result<GcStats> {
    let referenced: HashSet<SegmentId> = table
        .snapshot()?
        .log_data()
        .iter()
        .filter_map(|view| parse_data_file(view.path().as_ref()).map(|(segment, _)| segment))
        .collect();
    let store = table.object_store();
    // `from_std` only checks that the duration fits; the subtraction can still leave the
    // date range, so it is checked too and refused like any other bad argument.
    let out_of_range = || Error::Generic(format!("pk index gc: min_age {min_age:?} out of range"));
    let cutoff = chrono::Duration::from_std(min_age)
        .ok()
        .and_then(|age| chrono::Utc::now().checked_sub_signed(age))
        .ok_or_else(out_of_range)?;
    let objects: Vec<ObjectMeta> = store
        .list(Some(&Path::from(INDEX_DIR)))
        .try_collect()
        .await?;

    let mut stats = GcStats {
        listed: objects.len(),
        ..Default::default()
    };
    let mut doomed: Vec<ObjectMeta> = Vec::new();
    for meta in objects {
        match parse_segment_path(&meta.location) {
            None => stats.kept_unknown += 1,
            Some(segment) if referenced.contains(&segment) => stats.referenced += 1,
            Some(_) if meta.last_modified > cutoff => stats.kept_young += 1,
            Some(_) => doomed.push(meta),
        }
    }
    if dry_run {
        stats.deleted = doomed.len();
        stats.bytes_deleted = doomed.iter().map(|m| m.size).sum();
    } else {
        delete_segments(&store, doomed, &mut stats).await;
    }
    info!(
        listed = stats.listed,
        referenced = stats.referenced,
        deleted = stats.deleted,
        kept_young = stats.kept_young,
        kept_unknown = stats.kept_unknown,
        bytes_deleted = stats.bytes_deleted,
        errors = stats.errors,
        dry_run,
        "pk index gc finished"
    );
    Ok(stats)
}

/// Best-effort deletes; an object that is already gone counts as deleted.
async fn delete_segments(
    store: &std::sync::Arc<dyn ObjectStore>,
    doomed: Vec<ObjectMeta>,
    stats: &mut GcStats,
) {
    let mut results = futures::stream::iter(doomed)
        .map(|meta| async move {
            let result = match store.delete(&meta.location).await {
                Ok(()) | Err(object_store::Error::NotFound { .. }) => Ok(()),
                Err(e) => Err(e),
            };
            (meta, result)
        })
        .buffer_unordered(DELETE_CONCURRENCY);
    while let Some((meta, result)) = results.next().await {
        match result {
            Ok(()) => {
                stats.deleted += 1;
                stats.bytes_deleted += meta.size;
            }
            Err(error) => {
                warn!(path = %meta.location, %error, "pk index gc: could not delete a segment");
                stats.errors += 1;
            }
        }
    }
}
