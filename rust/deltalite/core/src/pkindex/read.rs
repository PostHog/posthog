//! Fetching the blocks of a segment object.
//!
//! A segment is read for a few partitions out of many, so the reader avoids fetching the
//! object whole: one suffix GET of [`TAIL_HINT`] bytes holds the trailer, the footer and,
//! for a small segment, every block. Only a footer longer than the tail costs a second
//! request, and only wanted blocks outside the tail are fetched. Neighbouring block ranges
//! (gaps up to 1 MiB) are merged into one ranged GET here rather than by
//! `ObjectStore::get_ranges`: `object_store`'s coalescing slices a merged read without
//! checking its length and panics when the store returns fewer bytes than asked, while
//! this reader turns a short read into a "truncated" error.
//!
//! The read has two steps, [`read_segment_tail`] and [`SegmentTail::read_blocks`], so a
//! caller can size a memory permit from the footer before it fetches the blocks.

use std::collections::HashSet;
use std::ops::Range;
use std::sync::Arc;

use bytes::Bytes;
use futures::{StreamExt, TryStreamExt};
use object_store::path::Path;
use object_store::{GetOptions, GetRange, ObjectStore};

use super::format::{
    check_signature, decode_footer, decode_referenced_block, decode_trailer, Block, BlockRef,
    Footer, FormatError, Partition, TRAILER_LEN,
};
use super::naming::{segment_path, SegmentId};
use crate::deadline::{io_deadline, with_deadline};
use crate::store::merge_ranges;

/// Bytes of the first (suffix) read of a segment.
pub const TAIL_HINT: u64 = 64 * 1024;
/// Ranged GETs one segment read runs at once.
const RANGE_CONCURRENCY: usize = 8;

/// Why a segment could not be read. `kind` is a static metric label: "missing" (no such
/// object), "io" (any other store error), "truncated" (the store returned fewer bytes than
/// asked) or a [`FormatError`] reason.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("pk index segment read failed ({kind}): {detail}")]
pub struct ReadError {
    pub kind: &'static str,
    pub detail: String,
}

impl ReadError {
    pub(crate) fn new(kind: &'static str, detail: impl Into<String>) -> Self {
        Self {
            kind,
            detail: detail.into(),
        }
    }
}

impl From<FormatError> for ReadError {
    fn from(e: FormatError) -> Self {
        Self {
            kind: e.reason,
            detail: e.detail,
        }
    }
}

impl From<object_store::Error> for ReadError {
    fn from(e: object_store::Error) -> Self {
        match e {
            object_store::Error::NotFound { .. } => Self::new("missing", e.to_string()),
            _ => Self::new("io", e.to_string()),
        }
    }
}

/// Blocks of one segment and what reading them cost.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SegmentRead {
    /// In object order. A partition can have several blocks.
    pub blocks: Vec<Block>,
    /// Bytes received from the store.
    pub bytes_read: u64,
    /// Requests sent; one per merged block range.
    pub requests: u32,
}

/// Reads the blocks of `partitions` from `segment`, a path relative to `store`'s root (the
/// table root). Fails unless the segment was written for `key_signature`.
pub async fn read_segment_blocks(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    key_signature: u64,
    partitions: &HashSet<Partition>,
) -> Result<SegmentRead, ReadError> {
    read_segment_blocks_with_hint(store, segment, key_signature, Some(partitions), TAIL_HINT).await
}

/// Reads every block of `segment`.
pub async fn read_whole_segment(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    key_signature: u64,
) -> Result<SegmentRead, ReadError> {
    read_segment_blocks_with_hint(store, segment, key_signature, None, TAIL_HINT).await
}

/// [`read_segment_blocks`] with another tail size; `partitions = None` reads every block.
pub async fn read_segment_blocks_with_hint(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    key_signature: u64,
    partitions: Option<&HashSet<Partition>>,
    tail_hint: u64,
) -> Result<SegmentRead, ReadError> {
    read_segment_tail_with_hint(store, segment, key_signature, tail_hint)
        .await?
        .read_blocks(store, partitions)
        .await
}

/// The footer of a segment and the tail bytes read with it.
#[derive(Debug)]
pub struct SegmentTail {
    path: Path,
    key_signature: u64,
    pub footer: Footer,
    tail: Bytes,
    tail_start: u64,
    /// Bytes received so far.
    pub bytes_read: u64,
    /// Requests sent so far.
    pub requests: u32,
}

/// First step of a read: the trailer and the footer, with one suffix GET of
/// [`TAIL_HINT`] (two when the footer is longer). Fails unless the segment was written
/// for `key_signature`.
pub async fn read_segment_tail(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    key_signature: u64,
) -> Result<SegmentTail, ReadError> {
    read_segment_tail_with_hint(store, segment, key_signature, TAIL_HINT).await
}

async fn read_segment_tail_with_hint(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    key_signature: u64,
    tail_hint: u64,
) -> Result<SegmentTail, ReadError> {
    let path = segment_path(segment);
    let mut bytes_read = 0u64;
    let mut requests = 0u32;

    let options = GetOptions {
        range: Some(GetRange::Suffix(tail_hint.max(TRAILER_LEN as u64))),
        ..Default::default()
    };
    requests += 1;
    let (object_len, tail_range, tail) = get_with_deadline(store, &path, options).await?;
    bytes_read += tail.len() as u64;
    if tail_range.end != object_len || tail.len() as u64 != tail_range.end - tail_range.start {
        return Err(ReadError::new(
            "truncated",
            format!(
                "suffix read of {path} returned {} bytes for {tail_range:?} of {object_len}",
                tail.len()
            ),
        ));
    }
    let tail_start = tail_range.start;

    let footer_len = u64::from(decode_trailer(&tail)?);
    let footer_start = object_len
        .checked_sub(TRAILER_LEN as u64 + footer_len)
        .ok_or_else(|| {
            ReadError::new(
                "truncated",
                format!("{path}: footer of {footer_len} bytes does not fit {object_len} bytes"),
            )
        })?;
    let footer_range = footer_start..footer_start + footer_len;
    let footer_bytes = if footer_start >= tail_start {
        slice(&tail, tail_start, &footer_range)
    } else {
        requests += 1;
        let bytes = get_bounded(store, &path, &footer_range).await?;
        bytes_read += bytes.len() as u64;
        check_len(&path, &footer_range, &bytes)?;
        bytes
    };
    let footer = decode_footer(&footer_bytes, Some(segment), object_len)?;
    check_signature(&footer, key_signature)?;
    Ok(SegmentTail {
        path,
        key_signature,
        footer,
        tail,
        tail_start,
        bytes_read,
        requests,
    })
}

impl SegmentTail {
    fn wanted<'a>(
        &'a self,
        partitions: Option<&'a HashSet<Partition>>,
    ) -> impl Iterator<Item = &'a BlockRef> + 'a {
        self.footer
            .blocks
            .iter()
            .filter(move |r| partitions.is_none_or(|p| p.contains(&r.partition)))
    }

    /// The ranges [`Self::read_blocks`] fetches for `partitions`: the wanted blocks outside
    /// the tail, merged with the gaps between them.
    fn merged_ranges(&self, partitions: Option<&HashSet<Partition>>) -> Vec<Range<u64>> {
        let remote: Vec<Range<u64>> = self
            .wanted(partitions)
            .filter(|r| r.offset < self.tail_start)
            .map(|r| r.range())
            .collect();
        merge_ranges(&remote)
    }

    /// Bytes a read of `partitions` (`None`: every block) holds at its peak: the tail, the
    /// merged ranges it fetches (gaps between wanted blocks included) and the decoded
    /// blocks.
    pub fn wanted_bytes(&self, partitions: Option<&HashSet<Partition>>) -> u64 {
        let fetched: u64 = self
            .merged_ranges(partitions)
            .iter()
            .map(|r| r.end - r.start)
            .sum();
        let decoded: u64 = self.wanted(partitions).map(|r| r.len).sum();
        self.tail.len() as u64 + fetched + decoded
    }

    /// Second step: the blocks of `partitions` (`None`: every block). Blocks inside the
    /// tail cost nothing; the others are fetched as merged ranges.
    pub async fn read_blocks(
        self,
        store: &Arc<dyn ObjectStore>,
        partitions: Option<&HashSet<Partition>>,
    ) -> Result<SegmentRead, ReadError> {
        let mut bytes_read = self.bytes_read;
        let mut requests = self.requests;
        let wanted: Vec<&BlockRef> = self.wanted(partitions).collect();
        let merged = self.merged_ranges(partitions);
        requests += merged.len() as u32;
        // Each future owns its inputs: a stream of futures that borrow them is not `Send`.
        let fetched: Vec<Bytes> = futures::stream::iter(merged.iter().cloned().map(|range| {
            let store = store.clone();
            let path = self.path.clone();
            async move { get_bounded(&store, &path, &range).await }
        }))
        .buffered(RANGE_CONCURRENCY)
        .try_collect()
        .await?;
        for (range, bytes) in merged.iter().zip(&fetched) {
            bytes_read += bytes.len() as u64;
            check_len(&self.path, range, bytes)?;
        }

        let mut blocks = Vec::with_capacity(wanted.len());
        for r in wanted {
            let range = r.range();
            let bytes = if r.offset >= self.tail_start {
                slice(&self.tail, self.tail_start, &range)
            } else {
                // Every remote range lies inside exactly one merged range.
                let i = merged.partition_point(|m| m.start <= range.start) - 1;
                slice(&fetched[i], merged[i].start, &range)
            };
            blocks.push(decode_referenced_block(&bytes, r, self.key_signature)?);
        }
        Ok(SegmentRead {
            blocks,
            bytes_read,
            requests,
        })
    }
}

async fn get_bounded(
    store: &Arc<dyn ObjectStore>,
    path: &Path,
    range: &Range<u64>,
) -> Result<Bytes, ReadError> {
    let options = GetOptions {
        range: Some(GetRange::Bounded(range.clone())),
        ..Default::default()
    };
    Ok(get_with_deadline(store, path, options).await?.2)
}

/// One GET, body included, under the I/O deadline that bounds the crate's other reads,
/// so a stalled store turns into a "io" fallback instead of a hung upsert. Returns the
/// object size, the range the store served and the bytes.
async fn get_with_deadline(
    store: &Arc<dyn ObjectStore>,
    path: &Path,
    options: GetOptions,
) -> object_store::Result<(u64, Range<u64>, Bytes)> {
    with_deadline(
        io_deadline(),
        || format!("pk index read of {path}"),
        async {
            let result = store.get_opts(path, options).await?;
            let size = result.meta.size;
            let range = result.range.clone();
            Ok((size, range, result.bytes().await?))
        },
    )
    .await
}

/// `range` of the object out of `buf`, which holds the object from `buf_start`. The
/// decoders checked that `range` lies inside the object and the reads checked `buf`'s
/// length; the clamps only keep a bug from panicking.
fn slice(buf: &Bytes, buf_start: u64, range: &Range<u64>) -> Bytes {
    let start = (range.start.saturating_sub(buf_start) as usize).min(buf.len());
    let end = (range.end.saturating_sub(buf_start) as usize).clamp(start, buf.len());
    buf.slice(start..end)
}

fn check_len(path: &Path, range: &Range<u64>, bytes: &Bytes) -> Result<(), ReadError> {
    if bytes.len() as u64 != range.end - range.start {
        return Err(ReadError::new(
            "truncated",
            format!("{path}: read of {range:?} returned {} bytes", bytes.len()),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests;
