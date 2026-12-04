//! Segment format v1: encoder and validating decoder.
//!
//! ```text
//! segment  := block* footer trailer
//! block    := "DLPKBLK1" u16 format_version u16 hash_scheme u64 key_signature
//!             partition u32 n_entries entry* u64 checksum
//! partition:= u8 tag (0 unpartitioned, 1 NULL, 2 value) [u32 len, utf8 bytes if tag 2]
//! entry    := u8 kind (0 written, 1 learned) u32 path_len utf8 path
//!             u64 file_size u64 num_rows u64 n_hashes n_hashes × u64 hash (strictly ascending)
//! footer   := "DLPKFTR1" u16 format_version u16 hash_scheme u32 flags [11 bytes segment id]
//!             u64 key_signature i64 created_unix_ms u32 n_blocks
//!             n_blocks × (partition u64 offset u64 len u32 n_entries) u64 checksum
//! trailer  := u32 footer_len u16 format_version u16 reserved "DLPKIDX1"
//! ```
//!
//! All integers are little-endian. A block checksum is `xxh64(BLOCK_SEED)` of every block
//! byte before it, a footer checksum `xxh64(FOOTER_SEED)` of every footer byte before it.
//!
//! The decoder is the guard against false negatives: a segment that decodes is exactly
//! what a v1 writer wrote. It never panics, checks every length against the bytes left
//! before it uses or allocates by it, and refuses anything it does not know (a nonzero
//! flag or reserved field, an unknown tag) instead of guessing.

use std::collections::BTreeMap;
use std::fmt;

use bytes::Bytes;
use twox_hash::XxHash64;

use super::naming::{SegmentId, SEGMENT_BYTES};

pub const FORMAT_VERSION: u16 = 1;
/// Hash scheme of the persisted key hashes (`pkhash` scheme 1).
pub const HASH_SCHEME: u16 = 1;
pub const BLOCK_SEED: u64 = 0x646c_706b_626c_6b31;
pub const FOOTER_SEED: u64 = 0x646c_706b_6674_7231;
pub const BLOCK_MAGIC: &[u8; 8] = b"DLPKBLK1";
pub const FOOTER_MAGIC: &[u8; 8] = b"DLPKFTR1";
pub const TRAILER_MAGIC: &[u8; 8] = b"DLPKIDX1";
pub const TRAILER_LEN: usize = 16;
/// Largest footer a reader fetches. A reader reserves memory for a footer of this size
/// before its first read, so a damaged trailer cannot make it allocate more; a writer whose
/// footer would be larger does not write the segment.
pub const MAX_FOOTER_BYTES: usize = 1024 * 1024;
/// A block is closed once the next entry would take it past this size.
pub const MAX_BLOCK_BYTES: usize = 32 * 1024 * 1024;
/// An entry with more hashes is dropped (its file is probed instead).
pub const MAX_ENTRY_HASHES: usize = 32 * 1024 * 1024;

const CHECKSUM_LEN: usize = 8;
/// magic, version, scheme, key signature.
const BLOCK_HEADER_LEN: usize = 8 + 2 + 2 + 8;
/// Header, the smallest partition, n_entries and the checksum.
pub const MIN_BLOCK_LEN: usize = BLOCK_HEADER_LEN + 1 + 4 + CHECKSUM_LEN;
/// kind, path_len, file_size, num_rows, n_hashes.
const MIN_ENTRY_LEN: usize = 1 + 4 + 8 + 8 + 8;
/// magic, version, scheme, flags, segment, key signature, created, n_blocks.
const FOOTER_HEADER_LEN: usize = 8 + 2 + 2 + 4 + SEGMENT_BYTES + 8 + 8 + 4;
pub const MIN_FOOTER_LEN: usize = FOOTER_HEADER_LEN + CHECKSUM_LEN;
/// The smallest partition, offset, len, n_entries.
const MIN_BLOCK_REF_LEN: usize = 1 + 8 + 8 + 4;

const PARTITION_UNPARTITIONED: u8 = 0;
const PARTITION_NULL: u8 = 1;
const PARTITION_VALUE: u8 = 2;

/// Why a segment, footer or block failed to decode. `reason` is a static metric label:
/// "magic", "version", "scheme", "truncated", "bounds", "checksum", "unsorted", "utf8",
/// "signature", "segment" or "count".
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("pk index segment {reason}: {detail}")]
pub struct FormatError {
    pub reason: &'static str,
    pub detail: String,
}

impl FormatError {
    fn new(reason: &'static str, detail: impl Into<String>) -> Self {
        Self {
            reason,
            detail: detail.into(),
        }
    }
}

type FResult<T> = std::result::Result<T, FormatError>;

/// The partition a block covers.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Partition {
    /// The table has no partition column.
    Unpartitioned,
    /// The partition value is NULL.
    Null,
    /// The partition value as the Delta log records it (not percent-encoded).
    Value(String),
}

impl Partition {
    fn encoded_len(&self) -> usize {
        match self {
            Partition::Unpartitioned | Partition::Null => 1,
            Partition::Value(v) => 1 + 4 + v.len(),
        }
    }

    fn encode(&self, out: &mut Vec<u8>) {
        match self {
            Partition::Unpartitioned => out.push(PARTITION_UNPARTITIONED),
            Partition::Null => out.push(PARTITION_NULL),
            Partition::Value(v) => {
                out.push(PARTITION_VALUE);
                put_len_u32(out, v.len());
                out.extend_from_slice(v.as_bytes());
            }
        }
    }
}

impl fmt::Display for Partition {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Partition::Unpartitioned => f.write_str("<unpartitioned>"),
            Partition::Null => f.write_str("<null>"),
            Partition::Value(v) => write!(f, "{v:?}"),
        }
    }
}

/// How an entry came to be.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum EntryKind {
    /// The writer hashed the keys while it wrote the file.
    Written,
    /// A probe read every key of an older file and recorded them.
    Learned,
}

impl EntryKind {
    fn tag(self) -> u8 {
        match self {
            EntryKind::Written => 0,
            EntryKind::Learned => 1,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            EntryKind::Written => "written",
            EntryKind::Learned => "learned",
        }
    }
}

/// The key hashes of one data file. `hashes` is strictly ascending once encoded; rows
/// with a NULL key component are counted in `num_rows` but have no hash.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub kind: EntryKind,
    /// Decoded path relative to the table root.
    pub path: String,
    pub file_size: u64,
    pub num_rows: u64,
    pub hashes: Vec<u64>,
}

impl Entry {
    fn encoded_len(&self) -> usize {
        MIN_ENTRY_LEN + self.path.len() + 8 * self.hashes.len()
    }

    fn encode(&self, out: &mut Vec<u8>) {
        out.push(self.kind.tag());
        put_len_u32(out, self.path.len());
        out.extend_from_slice(self.path.as_bytes());
        out.extend_from_slice(&self.file_size.to_le_bytes());
        out.extend_from_slice(&self.num_rows.to_le_bytes());
        out.extend_from_slice(&(self.hashes.len() as u64).to_le_bytes());
        for h in &self.hashes {
            out.extend_from_slice(&h.to_le_bytes());
        }
    }
}

/// A decoded block: entries of one partition.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Block {
    pub partition: Partition,
    pub key_signature: u64,
    pub entries: Vec<Entry>,
}

/// Where a block sits in the segment object.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BlockRef {
    pub partition: Partition,
    pub offset: u64,
    pub len: u64,
    pub n_entries: u32,
}

impl BlockRef {
    pub fn range(&self) -> std::ops::Range<u64> {
        self.offset..self.offset + self.len
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Footer {
    pub segment: SegmentId,
    pub key_signature: u64,
    pub created_unix_ms: i64,
    /// In object order; offsets ascend and blocks do not overlap.
    pub blocks: Vec<BlockRef>,
}

/// Collects entries for one segment and encodes it.
#[derive(Debug)]
pub struct SegmentBuilder {
    segment: SegmentId,
    key_signature: u64,
    max_block_bytes: usize,
    max_entry_hashes: usize,
    partitions: BTreeMap<Partition, Vec<Entry>>,
    approx_bytes: usize,
}

impl SegmentBuilder {
    pub fn new(segment: SegmentId, key_signature: u64) -> Self {
        Self::with_limits(segment, key_signature, MAX_BLOCK_BYTES, MAX_ENTRY_HASHES)
    }

    /// A builder with other size caps; tests use tiny ones to force block splits.
    pub fn with_limits(
        segment: SegmentId,
        key_signature: u64,
        max_block_bytes: usize,
        max_entry_hashes: usize,
    ) -> Self {
        Self {
            segment,
            key_signature,
            max_block_bytes,
            max_entry_hashes,
            partitions: BTreeMap::new(),
            approx_bytes: MIN_FOOTER_LEN + TRAILER_LEN,
        }
    }

    pub fn segment(&self) -> SegmentId {
        self.segment
    }

    pub fn key_signature(&self) -> u64 {
        self.key_signature
    }

    /// Adds the entry of one file. Sorts and deduplicates its hashes. Returns `false` and
    /// drops the entry when it has too many hashes, a length does not fit the format, or
    /// it has more distinct hashes than rows (a caller bug: a file cannot hold more
    /// distinct keys than rows).
    pub fn add(&mut self, partition: Partition, mut entry: Entry) -> bool {
        entry.hashes.sort_unstable();
        entry.hashes.dedup();
        if entry.hashes.len() > self.max_entry_hashes
            || u32::try_from(entry.path.len()).is_err()
            || matches!(&partition, Partition::Value(v) if u32::try_from(v.len()).is_err())
        {
            return false;
        }
        if entry.hashes.len() as u64 > entry.num_rows {
            debug_assert!(
                false,
                "pk index entry for {} has {} distinct hashes but {} rows",
                entry.path,
                entry.hashes.len(),
                entry.num_rows
            );
            return false;
        }
        self.approx_bytes += entry.encoded_len();
        let entries = self.partitions.entry(partition).or_insert_with_key(|p| {
            self.approx_bytes += BLOCK_HEADER_LEN + p.encoded_len() + 4 + CHECKSUM_LEN;
            self.approx_bytes += MIN_BLOCK_REF_LEN - 1 + p.encoded_len();
            Vec::new()
        });
        entries.push(entry);
        true
    }

    pub fn is_empty(&self) -> bool {
        self.partitions.is_empty()
    }

    /// Encoded size, exact up to extra blocks from splits.
    pub fn approx_bytes(&self) -> usize {
        self.approx_bytes
    }

    /// Encodes the segment: blocks in partition order, then the footer and the trailer.
    pub fn finish(self, created_unix_ms: i64) -> Bytes {
        self.encode(created_unix_ms)
    }

    /// The entries added, by partition. With [`Self::encode`], lets a caller write the
    /// segment and then hand the same hashes on without a copy.
    pub fn into_entries(self) -> impl Iterator<Item = (Partition, Entry)> {
        self.partitions
            .into_iter()
            .flat_map(|(p, entries)| entries.into_iter().map(move |e| (p.clone(), e)))
    }

    /// [`Self::finish`] that keeps the builder.
    pub fn encode(&self, created_unix_ms: i64) -> Bytes {
        let mut out = Vec::with_capacity(self.approx_bytes);
        let mut refs = Vec::new();
        for (partition, entries) in &self.partitions {
            let overhead = BLOCK_HEADER_LEN + partition.encoded_len() + 4 + CHECKSUM_LEN;
            let mut start = 0;
            let mut size = overhead;
            for (i, entry) in entries.iter().enumerate() {
                let len = entry.encoded_len();
                let full = i > start
                    && (size.saturating_add(len) > self.max_block_bytes
                        || i - start == u32::MAX as usize);
                if full {
                    refs.push(write_block(
                        &mut out,
                        partition,
                        self.key_signature,
                        &entries[start..i],
                    ));
                    start = i;
                    size = overhead;
                }
                size = size.saturating_add(len);
            }
            refs.push(write_block(
                &mut out,
                partition,
                self.key_signature,
                &entries[start..],
            ));
        }
        let footer = encode_footer(self.segment, self.key_signature, created_unix_ms, &refs);
        out.extend_from_slice(&footer);
        out.extend_from_slice(&encode_trailer(footer.len()));
        Bytes::from(out)
    }
}

fn write_block(
    out: &mut Vec<u8>,
    partition: &Partition,
    key_signature: u64,
    entries: &[Entry],
) -> BlockRef {
    let offset = out.len() as u64;
    let block = encode_block(partition, key_signature, entries);
    out.extend_from_slice(&block);
    BlockRef {
        partition: partition.clone(),
        offset,
        len: block.len() as u64,
        n_entries: entries.len() as u32,
    }
}

/// Encodes one block as given, without the builder's checks (tests forge blocks with it).
pub(crate) fn encode_block(
    partition: &Partition,
    key_signature: u64,
    entries: &[Entry],
) -> Vec<u8> {
    let mut out = Vec::new();
    out.extend_from_slice(BLOCK_MAGIC);
    out.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
    out.extend_from_slice(&HASH_SCHEME.to_le_bytes());
    out.extend_from_slice(&key_signature.to_le_bytes());
    partition.encode(&mut out);
    put_len_u32(&mut out, entries.len());
    for entry in entries {
        entry.encode(&mut out);
    }
    seal(&mut out, BLOCK_SEED);
    out
}

/// Encodes a footer as given, without checks (tests forge footers with it).
pub(crate) fn encode_footer(
    segment: SegmentId,
    key_signature: u64,
    created_unix_ms: i64,
    refs: &[BlockRef],
) -> Vec<u8> {
    let mut out = Vec::new();
    out.extend_from_slice(FOOTER_MAGIC);
    out.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
    out.extend_from_slice(&HASH_SCHEME.to_le_bytes());
    out.extend_from_slice(&0u32.to_le_bytes());
    out.extend_from_slice(&segment.as_bytes());
    out.extend_from_slice(&key_signature.to_le_bytes());
    out.extend_from_slice(&created_unix_ms.to_le_bytes());
    put_len_u32(&mut out, refs.len());
    for r in refs {
        r.partition.encode(&mut out);
        out.extend_from_slice(&r.offset.to_le_bytes());
        out.extend_from_slice(&r.len.to_le_bytes());
        out.extend_from_slice(&r.n_entries.to_le_bytes());
    }
    seal(&mut out, FOOTER_SEED);
    out
}

pub(crate) fn encode_trailer(footer_len: usize) -> [u8; TRAILER_LEN] {
    let mut out = [0u8; TRAILER_LEN];
    let len = u32::try_from(footer_len).unwrap_or(u32::MAX);
    out[0..4].copy_from_slice(&len.to_le_bytes());
    out[4..6].copy_from_slice(&FORMAT_VERSION.to_le_bytes());
    out[8..16].copy_from_slice(TRAILER_MAGIC);
    out
}

/// Appends the checksum of everything in `out`.
fn seal(out: &mut Vec<u8>, seed: u64) {
    let checksum = XxHash64::oneshot(seed, out);
    out.extend_from_slice(&checksum.to_le_bytes());
}

/// Lengths are checked by the builder; a value that does not fit becomes `u32::MAX`, which
/// no decoder accepts.
fn put_len_u32(out: &mut Vec<u8>, len: usize) {
    out.extend_from_slice(&u32::try_from(len).unwrap_or(u32::MAX).to_le_bytes());
}

/// Bounds-checked little-endian reads over a byte slice.
struct Cursor<'a> {
    buf: &'a [u8],
    pos: usize,
    what: &'static str,
}

impl<'a> Cursor<'a> {
    fn new(buf: &'a [u8], what: &'static str) -> Self {
        Self { buf, pos: 0, what }
    }

    fn remaining(&self) -> usize {
        self.buf.len() - self.pos
    }

    fn take(&mut self, n: usize) -> FResult<&'a [u8]> {
        if n > self.remaining() {
            return Err(FormatError::new(
                "truncated",
                format!(
                    "{} needs {n} bytes at offset {}, {} left",
                    self.what,
                    self.pos,
                    self.remaining()
                ),
            ));
        }
        let out = &self.buf[self.pos..self.pos + n];
        self.pos += n;
        Ok(out)
    }

    fn array<const N: usize>(&mut self) -> FResult<[u8; N]> {
        let mut out = [0u8; N];
        out.copy_from_slice(self.take(N)?);
        Ok(out)
    }

    fn u8(&mut self) -> FResult<u8> {
        Ok(self.array::<1>()?[0])
    }

    fn u16(&mut self) -> FResult<u16> {
        Ok(u16::from_le_bytes(self.array()?))
    }

    fn u32(&mut self) -> FResult<u32> {
        Ok(u32::from_le_bytes(self.array()?))
    }

    fn u64(&mut self) -> FResult<u64> {
        Ok(u64::from_le_bytes(self.array()?))
    }

    fn i64(&mut self) -> FResult<i64> {
        Ok(i64::from_le_bytes(self.array()?))
    }

    /// Fails unless `count` items of at least `min_len` bytes each can still follow.
    fn check_count(&self, count: u64, min_len: usize, item: &str) -> FResult<()> {
        let needed = count.checked_mul(min_len as u64);
        match needed {
            Some(n) if n <= self.remaining() as u64 => Ok(()),
            _ => Err(FormatError::new(
                "truncated",
                format!(
                    "{} claims {count} {item}s but has {} bytes left",
                    self.what,
                    self.remaining()
                ),
            )),
        }
    }

    fn finish(&self) -> FResult<()> {
        if self.remaining() != 0 {
            return Err(FormatError::new(
                "bounds",
                format!("{} has {} trailing bytes", self.what, self.remaining()),
            ));
        }
        Ok(())
    }

    fn partition(&mut self) -> FResult<Partition> {
        match self.u8()? {
            PARTITION_UNPARTITIONED => Ok(Partition::Unpartitioned),
            PARTITION_NULL => Ok(Partition::Null),
            PARTITION_VALUE => {
                let len = self.u32()? as usize;
                Ok(Partition::Value(self.utf8(len, "partition value")?))
            }
            tag => Err(FormatError::new(
                "version",
                format!("{} has unknown partition tag {tag}", self.what),
            )),
        }
    }

    fn utf8(&mut self, len: usize, field: &str) -> FResult<String> {
        let bytes = self.take(len)?;
        std::str::from_utf8(bytes)
            .map(str::to_owned)
            .map_err(|e| FormatError::new("utf8", format!("{} {field}: {e}", self.what)))
    }
}

/// Checks the magic, version and scheme that open a block or a footer.
fn check_header(c: &mut Cursor<'_>, magic: &[u8; 8]) -> FResult<()> {
    if c.take(8)? != magic {
        return Err(FormatError::new("magic", format!("{} magic", c.what)));
    }
    let version = c.u16()?;
    if version != FORMAT_VERSION {
        return Err(FormatError::new(
            "version",
            format!("{} format version {version}", c.what),
        ));
    }
    let scheme = c.u16()?;
    if scheme != HASH_SCHEME {
        return Err(FormatError::new(
            "scheme",
            format!("{} hash scheme {scheme}", c.what),
        ));
    }
    Ok(())
}

/// Splits off the trailing checksum and verifies it.
fn check_checksum<'a>(bytes: &'a [u8], seed: u64, min_len: usize, what: &str) -> FResult<&'a [u8]> {
    if bytes.len() < min_len {
        return Err(FormatError::new(
            "truncated",
            format!("{what} is {} bytes, at least {min_len} needed", bytes.len()),
        ));
    }
    let (body, sum) = bytes.split_at(bytes.len() - CHECKSUM_LEN);
    let mut stored = [0u8; CHECKSUM_LEN];
    stored.copy_from_slice(sum);
    if XxHash64::oneshot(seed, body) != u64::from_le_bytes(stored) {
        return Err(FormatError::new("checksum", format!("{what} checksum")));
    }
    Ok(body)
}

/// Decodes the trailer from the last [`TRAILER_LEN`] bytes of `tail` and returns the
/// footer length.
pub fn decode_trailer(tail: &[u8]) -> FResult<u32> {
    if tail.len() < TRAILER_LEN {
        return Err(FormatError::new(
            "truncated",
            format!("object of {} bytes has no trailer", tail.len()),
        ));
    }
    let mut c = Cursor::new(&tail[tail.len() - TRAILER_LEN..], "trailer");
    let footer_len = c.u32()?;
    let version = c.u16()?;
    let reserved = c.u16()?;
    if c.take(8)? != TRAILER_MAGIC {
        return Err(FormatError::new("magic", "trailer magic"));
    }
    if version != FORMAT_VERSION {
        return Err(FormatError::new(
            "version",
            format!("trailer format version {version}"),
        ));
    }
    if footer_len as usize > MAX_FOOTER_BYTES {
        return Err(FormatError::new(
            "bounds",
            format!("footer of {footer_len} bytes is over the {MAX_FOOTER_BYTES}-byte cap"),
        ));
    }
    if reserved != 0 {
        return Err(FormatError::new(
            "version",
            format!("trailer reserved field {reserved}"),
        ));
    }
    if (footer_len as usize) < MIN_FOOTER_LEN {
        return Err(FormatError::new(
            "bounds",
            format!("footer length {footer_len} is below {MIN_FOOTER_LEN}"),
        ));
    }
    Ok(footer_len)
}

/// Decodes the footer (exactly the footer bytes) of an object of `object_len` bytes.
/// `expected` is the segment id the object path names.
pub fn decode_footer(
    bytes: &[u8],
    expected: Option<SegmentId>,
    object_len: u64,
) -> FResult<Footer> {
    let mut c = Cursor::new(bytes, "footer");
    check_header(&mut c, FOOTER_MAGIC)?;
    let flags = c.u32()?;
    if flags != 0 {
        return Err(FormatError::new(
            "version",
            format!("footer flags {flags:#x}"),
        ));
    }
    let body = check_checksum(bytes, FOOTER_SEED, MIN_FOOTER_LEN, "footer")?;
    let mut c = Cursor::new(body, "footer");
    c.pos = 8 + 2 + 2 + 4;
    let segment = SegmentId::from_bytes(c.array()?)
        .ok_or_else(|| FormatError::new("segment", "footer segment id exceeds 82 bits"))?;
    if let Some(expected) = expected {
        if segment != expected {
            return Err(FormatError::new(
                "segment",
                format!("footer names segment {segment}, path names {expected}"),
            ));
        }
    }
    let key_signature = c.u64()?;
    let created_unix_ms = c.i64()?;
    let n_blocks = c.u32()?;
    c.check_count(u64::from(n_blocks), MIN_BLOCK_REF_LEN, "block ref")?;

    let blocks_end = object_len
        .checked_sub((TRAILER_LEN + bytes.len()) as u64)
        .ok_or_else(|| {
            FormatError::new(
                "bounds",
                format!(
                    "footer of {} bytes does not fit an object of {object_len}",
                    bytes.len()
                ),
            )
        })?;
    let mut blocks = Vec::with_capacity(n_blocks as usize);
    let mut prev_end = 0u64;
    for i in 0..n_blocks {
        let partition = c.partition()?;
        let offset = c.u64()?;
        let len = c.u64()?;
        let n_entries = c.u32()?;
        let end = offset.checked_add(len);
        let in_bounds = matches!(end, Some(end) if offset >= prev_end && end <= blocks_end)
            && len >= MIN_BLOCK_LEN as u64
            && usize::try_from(len).is_ok();
        if !in_bounds {
            return Err(FormatError::new(
                "bounds",
                format!(
                    "block {i} at {offset}+{len} (previous end {prev_end}, blocks end {blocks_end})"
                ),
            ));
        }
        prev_end = offset + len;
        blocks.push(BlockRef {
            partition,
            offset,
            len,
            n_entries,
        });
    }
    c.finish()?;
    Ok(Footer {
        segment,
        key_signature,
        created_unix_ms,
        blocks,
    })
}

/// Decodes one block (exactly its bytes) and checks it belongs to `key_signature`.
pub fn decode_block(bytes: &[u8], key_signature: u64) -> FResult<Block> {
    let mut c = Cursor::new(bytes, "block");
    check_header(&mut c, BLOCK_MAGIC)?;
    let body = check_checksum(bytes, BLOCK_SEED, MIN_BLOCK_LEN, "block")?;
    let mut c = Cursor::new(body, "block");
    c.pos = 8 + 2 + 2;
    let signature = c.u64()?;
    if signature != key_signature {
        return Err(FormatError::new(
            "signature",
            format!("block key signature {signature:#x}, expected {key_signature:#x}"),
        ));
    }
    let partition = c.partition()?;
    let n_entries = c.u32()?;
    c.check_count(u64::from(n_entries), MIN_ENTRY_LEN, "entry")?;
    let mut entries = Vec::with_capacity(n_entries as usize);
    for _ in 0..n_entries {
        entries.push(decode_entry(&mut c)?);
    }
    c.finish()?;
    Ok(Block {
        partition,
        key_signature: signature,
        entries,
    })
}

fn decode_entry(c: &mut Cursor<'_>) -> FResult<Entry> {
    let kind = match c.u8()? {
        0 => EntryKind::Written,
        1 => EntryKind::Learned,
        tag => {
            return Err(FormatError::new(
                "version",
                format!("unknown entry kind {tag}"),
            ))
        }
    };
    let path_len = c.u32()? as usize;
    let path = c.utf8(path_len, "path")?;
    let file_size = c.u64()?;
    let num_rows = c.u64()?;
    let n_hashes = c.u64()?;
    if n_hashes > num_rows {
        return Err(FormatError::new(
            "count",
            format!("entry {path:?} has {n_hashes} hashes but {num_rows} rows"),
        ));
    }
    c.check_count(n_hashes, 8, "hash")?;
    let mut hashes = Vec::with_capacity(n_hashes as usize);
    for _ in 0..n_hashes {
        let h = c.u64()?;
        if hashes.last().is_some_and(|&prev| prev >= h) {
            return Err(FormatError::new(
                "unsorted",
                format!("entry {path:?} hashes are not strictly ascending"),
            ));
        }
        hashes.push(h);
    }
    Ok(Entry {
        kind,
        path,
        file_size,
        num_rows,
        hashes,
    })
}

/// Decodes a block and checks it is the one `block_ref` describes.
pub fn decode_referenced_block(
    bytes: &[u8],
    block_ref: &BlockRef,
    key_signature: u64,
) -> FResult<Block> {
    let block = decode_block(bytes, key_signature)?;
    if block.partition != block_ref.partition {
        return Err(FormatError::new(
            "bounds",
            format!(
                "block at {} holds partition {}, footer says {}",
                block_ref.offset, block.partition, block_ref.partition
            ),
        ));
    }
    if block.entries.len() != block_ref.n_entries as usize {
        return Err(FormatError::new(
            "count",
            format!(
                "block at {} holds {} entries, footer says {}",
                block_ref.offset,
                block.entries.len(),
                block_ref.n_entries
            ),
        ));
    }
    Ok(block)
}

/// Decodes a whole segment object held in memory.
pub fn decode_segment(
    object: &[u8],
    expected: Option<SegmentId>,
    key_signature: u64,
) -> FResult<(Footer, Vec<Block>)> {
    let footer_len = decode_trailer(object)? as usize;
    let footer_start = object
        .len()
        .checked_sub(TRAILER_LEN)
        .and_then(|n| n.checked_sub(footer_len))
        .ok_or_else(|| {
            FormatError::new(
                "truncated",
                format!(
                    "footer of {footer_len} bytes does not fit an object of {}",
                    object.len()
                ),
            )
        })?;
    let footer = decode_footer(
        &object[footer_start..footer_start + footer_len],
        expected,
        object.len() as u64,
    )?;
    check_signature(&footer, key_signature)?;
    let blocks = footer
        .blocks
        .iter()
        .map(|r| {
            // decode_footer checked the range against the object length.
            let range = r.offset as usize..(r.offset + r.len) as usize;
            decode_referenced_block(&object[range], r, key_signature)
        })
        .collect::<FResult<Vec<_>>>()?;
    Ok((footer, blocks))
}

/// Fails unless the footer was written for `key_signature`.
pub fn check_signature(footer: &Footer, key_signature: u64) -> FResult<()> {
    if footer.key_signature != key_signature {
        return Err(FormatError::new(
            "signature",
            format!(
                "footer key signature {:#x}, expected {key_signature:#x}",
                footer.key_signature
            ),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests;
