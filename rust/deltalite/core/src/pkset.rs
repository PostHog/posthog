//! Multi-column primary-key hash set with SQL NULL semantics.
//!
//! Keys are encoded with arrow-row's `RowConverter`, which gives a byte-comparable,
//! type-aware encoding of a tuple of arrays. Equality on the encoded bytes is exactly
//! equality on the tuple values, provided both sides were encoded with the same
//! converter (hence the same data types) -- which is why callers must cast both the
//! source batch and every existing row group to the table schema first.
//!
//! SQL semantics that matter here: `NULL = NULL` is *not* true. A source row with a NULL
//! in any PK column can therefore never match a target row, so it must be excluded from
//! the set; and a target row with a NULL in any PK column can never be matched, so it is
//! never probed. Getting this wrong silently corrupts tables, so it is handled
//! explicitly on both sides rather than left to the encoding.
//!
//! The 64-bit key hashes the set hands out (for the probe cache and the PK index) come
//! from [`crate::pkhash::KeyHasher`], not from the arrow-row bytes, so they stay stable
//! across releases. The exact match stays on the arrow-row bytes.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};

use arrow_array::{Array, RecordBatch};
use arrow_row::{RowConverter, SortField};
use arrow_schema::SchemaRef;

use crate::errors::{Error, Result};
use crate::pkhash::KeyHasher;

/// A hash set of primary-key tuples with SQL NULL semantics (NULL never matches).
pub struct PkSet {
    converter: RowConverter,
    hasher: KeyHasher,
    /// Each key with its ordinal, the order in which it was inserted.
    keys: HashMap<Box<[u8]>, u32>,
    /// The hash of every key in `keys`, by ordinal.
    key_hashes: Vec<u64>,
    /// Whether `key_hashes` is kept (see [`PkSet::with_hashes`]).
    keep_hashes: bool,
    /// `key_hashes` sorted and deduplicated, built on first use after the last insert.
    sorted_hashes: OnceLock<Arc<[u64]>>,
    /// One bit per ordinal, set when [`Self::contains_rows`] matches the key; `None`
    /// unless [`Self::track_matches`] was called. Atomic, because readers share the set.
    matched: Option<Box<[AtomicU64]>>,
    pk_indices: Vec<usize>,
    /// Number of source rows skipped because they carry a NULL PK component.
    pub null_pk_rows: usize,
}

/// True where the row has no NULL in any of `cols` (i.e. the row is matchable).
fn matchable_mask(cols: &[Arc<dyn Array>], num_rows: usize) -> Vec<bool> {
    let mut mask = vec![true; num_rows];
    for c in cols {
        if c.null_count() == 0 {
            continue;
        }
        for (i, m) in mask.iter_mut().enumerate() {
            if c.is_null(i) {
                *m = false;
            }
        }
    }
    mask
}

impl PkSet {
    /// Build an empty set keyed on `primary_keys`, whose types are taken from `schema`. It
    /// keeps the scheme-1 hash of every key for [`Self::sorted_key_hashes`].
    pub fn new(schema: &SchemaRef, primary_keys: &[String]) -> Result<Self> {
        Self::with_hashes(schema, primary_keys, true)
    }

    /// [`Self::new`], keeping the key hashes only when `keep_hashes`. An exact-match-only
    /// set (no probe cache, no index lookup) skips hashing every source key.
    pub fn with_hashes(
        schema: &SchemaRef,
        primary_keys: &[String],
        keep_hashes: bool,
    ) -> Result<Self> {
        if primary_keys.is_empty() {
            return Err(Error::Generic("primary_keys must not be empty".into()));
        }
        let mut pk_indices = Vec::with_capacity(primary_keys.len());
        let mut fields = Vec::with_capacity(primary_keys.len());
        let mut types = Vec::with_capacity(primary_keys.len());
        for pk in primary_keys {
            let idx = schema.index_of(pk).map_err(|_| {
                Error::SchemaMismatch(format!(
                    "primary key column '{pk}' not found in table schema"
                ))
            })?;
            pk_indices.push(idx);
            fields.push(SortField::new(schema.field(idx).data_type().clone()));
            types.push(schema.field(idx).data_type().clone());
        }
        let converter =
            RowConverter::new(fields).map_err(|e| Error::Generic(format!("row converter: {e}")))?;
        Ok(Self {
            converter,
            hasher: KeyHasher::new(&types)?,
            keys: HashMap::new(),
            key_hashes: Vec::new(),
            keep_hashes,
            sorted_hashes: OnceLock::new(),
            matched: None,
            pk_indices,
            null_pk_rows: 0,
        })
    }

    fn pk_columns(&self, batch: &RecordBatch) -> Vec<Arc<dyn Array>> {
        self.pk_indices
            .iter()
            .map(|i| batch.column(*i).clone())
            .collect()
    }

    /// Insert every matchable row of the given PK columns, returning how many were
    /// already present (duplicates). `cols` must be the PK columns in primary-key
    /// order, with the table schema's PK types (see `contains_any_columns`). Lets
    /// callers feed the set from narrow column selections without materialising a
    /// full-width batch; the set persists across calls, so duplicates spanning calls
    /// are still counted.
    pub fn insert_columns(&mut self, cols: &[Arc<dyn Array>], num_rows: usize) -> Result<usize> {
        let hashes: Vec<Option<u64>> = if self.keep_hashes {
            self.hasher.hash_rows(cols, num_rows)?
        } else {
            matchable_mask(cols, num_rows)
                .into_iter()
                .map(|m| m.then_some(0))
                .collect()
        };
        let rows = self
            .converter
            .convert_columns(cols)
            .map_err(|e| Error::Generic(format!("row encode: {e}")))?;

        self.sorted_hashes = OnceLock::new();
        self.matched = None;
        let mut duplicates = 0;
        for (i, hash) in hashes.into_iter().enumerate() {
            let Some(hash) = hash else {
                self.null_pk_rows += 1;
                continue;
            };
            let ordinal = u32::try_from(self.keys.len())
                .map_err(|_| Error::Generic("more than u32::MAX primary keys in a set".into()))?;
            match self.keys.entry(rows.row(i).as_ref().into()) {
                std::collections::hash_map::Entry::Vacant(slot) => {
                    slot.insert(ordinal);
                    if self.keep_hashes {
                        self.key_hashes.push(hash);
                    }
                }
                std::collections::hash_map::Entry::Occupied(_) => duplicates += 1,
            }
        }
        Ok(duplicates)
    }

    /// Whether *any* row of the given PK columns is present in the set.
    ///
    /// `cols` must be the PK columns in primary-key order, already cast to the same
    /// data types this set was built with (the table schema's PK types) -- otherwise the
    /// row encodings would not be comparable. Used by the per-file probe, which reads
    /// only the PK columns of a candidate file and therefore has no full-schema batch.
    pub fn contains_any_columns(&self, cols: &[Arc<dyn Array>], num_rows: usize) -> Result<bool> {
        if self.keys.is_empty() || num_rows == 0 {
            return Ok(false);
        }
        let mask = matchable_mask(cols, num_rows);
        let rows = self
            .converter
            .convert_columns(cols)
            .map_err(|e| Error::Generic(format!("row encode: {e}")))?;
        Ok((0..num_rows).any(|i| mask[i] && self.keys.contains_key(rows.row(i).as_ref())))
    }

    /// [`Self::contains_any_columns`] that also appends the hash of every matchable row
    /// to `hashes` (see [`crate::probecache`]). It reads every row only when `hashes` is
    /// given; without it, it stops at the first match.
    pub fn probe_columns(
        &self,
        cols: &[Arc<dyn Array>],
        num_rows: usize,
        hashes: Option<&mut Vec<u64>>,
    ) -> Result<bool> {
        let Some(hashes) = hashes else {
            return self.contains_any_columns(cols, num_rows);
        };
        if num_rows == 0 {
            return Ok(false);
        }
        self.hasher.hash_columns(cols, num_rows, hashes)?;
        self.contains_any_columns(cols, num_rows)
    }

    /// Append the hash of every matchable row of the given PK columns to `hashes`.
    pub fn hash_columns(
        &self,
        cols: &[Arc<dyn Array>],
        num_rows: usize,
        hashes: &mut Vec<u64>,
    ) -> Result<()> {
        self.hasher.hash_columns(cols, num_rows, hashes)
    }

    /// The sorted, deduplicated hashes of the keys in the set. Sorted once and shared,
    /// because every partition worker of an upsert across partitions asks for them.
    /// `None` for a set built without hashes: an empty list would read as "no source key"
    /// and skip files, so a caller that needs hashes must ask for them at build time.
    pub fn sorted_key_hashes(&self) -> Option<Arc<[u64]>> {
        if !self.keep_hashes {
            return None;
        }
        Some(
            self.sorted_hashes
                .get_or_init(|| {
                    let mut out = self.key_hashes.clone();
                    out.sort_unstable();
                    out.dedup();
                    out.into()
                })
                .clone(),
        )
    }

    /// Record from now on which keys [`Self::contains_rows`] matches (see
    /// [`Self::matched_keys`]). A later insert turns the tracking off.
    pub fn track_matches(&mut self) {
        // One bit per key ordinal; `key_hashes` is empty for a set built without hashes.
        let words = self.keys.len().div_ceil(64);
        self.matched = Some((0..words).map(|_| AtomicU64::new(0)).collect());
    }

    /// Distinct keys that [`Self::contains_rows`] matched since [`Self::track_matches`].
    pub fn matched_keys(&self) -> usize {
        self.matched.as_ref().map_or(0, |words| {
            words
                .iter()
                .map(|w| w.load(Ordering::Relaxed).count_ones() as usize)
                .sum()
        })
    }

    /// For each row of `batch`, whether it is replaced by a source row.
    pub fn contains_rows(&self, batch: &RecordBatch) -> Result<Vec<bool>> {
        let cols = self.pk_columns(batch);
        let mask = matchable_mask(&cols, batch.num_rows());
        let rows = self
            .converter
            .convert_columns(&cols)
            .map_err(|e| Error::Generic(format!("row encode: {e}")))?;

        Ok((0..batch.num_rows())
            .map(|i| {
                if !mask[i] {
                    return false;
                }
                let Some(&ordinal) = self.keys.get(rows.row(i).as_ref()) else {
                    return false;
                };
                if let Some(words) = &self.matched {
                    let bit = 1u64 << (ordinal % 64);
                    words[ordinal as usize / 64].fetch_or(bit, Ordering::Relaxed);
                }
                true
            })
            .collect())
    }

    /// Number of matchable keys in the set.
    pub fn len(&self) -> usize {
        self.keys.len()
    }

    /// True when the set holds no matchable key (e.g. every source row had a NULL PK).
    pub fn is_empty(&self) -> bool {
        self.keys.is_empty()
    }

    /// The hasher of this set's PK types.
    pub fn hasher(&self) -> &KeyHasher {
        &self.hasher
    }

    /// Resident bytes of the encoded key set and its hashes (excluding `HashMap`
    /// overhead). Used by the source-size guard to report how large a rejected set was.
    pub fn approx_bytes(&self) -> usize {
        self.keys.keys().map(|k| k.len() + 48).sum::<usize>()
            + self.key_hashes.capacity() * std::mem::size_of::<u64>()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow_array::{Int64Array, StringArray};
    use arrow_schema::{DataType, Field, Schema};

    fn schema() -> SchemaRef {
        Arc::new(Schema::new(vec![
            Field::new("id", DataType::Utf8, true),
            Field::new("tenant", DataType::Int64, true),
            Field::new("payload", DataType::Utf8, true),
        ]))
    }

    fn batch(ids: Vec<Option<&str>>, tenants: Vec<Option<i64>>) -> RecordBatch {
        let n = ids.len();
        RecordBatch::try_new(
            schema(),
            vec![
                Arc::new(StringArray::from(ids)),
                Arc::new(Int64Array::from(tenants)),
                Arc::new(StringArray::from(vec![Some("x"); n])),
            ],
        )
        .unwrap()
    }

    fn cols(b: &RecordBatch, names: &[&str]) -> Vec<Arc<dyn Array>> {
        names
            .iter()
            .map(|n| b.column_by_name(n).unwrap().clone())
            .collect()
    }

    #[test]
    fn null_pk_rows_are_never_inserted_and_never_match() {
        let s = schema();
        let mut set = PkSet::new(&s, &["id".to_string()]).unwrap();
        let src = batch(vec![Some("a"), None, None], vec![Some(1), Some(2), Some(3)]);
        let dup = set.insert_columns(&cols(&src, &["id"]), 3).unwrap();
        // Two NULL-keyed rows: not duplicates of each other (NULL != NULL), not inserted.
        assert_eq!(dup, 0);
        assert_eq!(set.null_pk_rows, 2);
        assert_eq!(set.len(), 1);

        // A NULL-keyed target row never matches, even though the set contains keys.
        let target = batch(vec![Some("a"), None], vec![Some(9), Some(9)]);
        assert_eq!(set.contains_rows(&target).unwrap(), vec![true, false]);
    }

    #[test]
    fn null_in_any_composite_component_excludes_the_row() {
        let s = schema();
        let pks = vec!["id".to_string(), "tenant".to_string()];
        let mut set = PkSet::new(&s, &pks).unwrap();
        let src = batch(
            vec![Some("a"), Some("b"), None],
            vec![Some(1), None, Some(3)],
        );
        set.insert_columns(&cols(&src, &["id", "tenant"]), 3)
            .unwrap();
        assert_eq!(set.len(), 1); // only ("a", 1)
        assert_eq!(set.null_pk_rows, 2);

        // Only the exact tuple matches.
        let target = batch(
            vec![Some("a"), Some("a"), Some("b")],
            vec![Some(1), Some(2), None],
        );
        assert_eq!(
            set.contains_rows(&target).unwrap(),
            vec![true, false, false]
        );
    }

    #[test]
    fn duplicates_are_counted_within_and_across_insert_calls() {
        let s = schema();
        let mut set = PkSet::new(&s, &["id".to_string()]).unwrap();
        let b1 = batch(vec![Some("a"), Some("a")], vec![Some(1), Some(2)]);
        assert_eq!(set.insert_columns(&cols(&b1, &["id"]), 2).unwrap(), 1);
        // The same key arriving in a later call is still a duplicate.
        let b2 = batch(vec![Some("a"), Some("b")], vec![Some(3), Some(4)]);
        assert_eq!(set.insert_columns(&cols(&b2, &["id"]), 2).unwrap(), 1);
        assert_eq!(set.len(), 2);
    }

    #[test]
    fn contains_any_columns_short_circuits_and_respects_nulls() {
        let s = schema();
        let mut set = PkSet::new(&s, &["id".to_string()]).unwrap();
        let src = batch(vec![Some("hit")], vec![Some(1)]);
        set.insert_columns(&cols(&src, &["id"]), 1).unwrap();

        let miss = batch(vec![Some("x"), None], vec![Some(1), Some(2)]);
        assert!(!set.contains_any_columns(&cols(&miss, &["id"]), 2).unwrap());
        let hit = batch(vec![Some("x"), Some("hit")], vec![Some(1), Some(2)]);
        assert!(set.contains_any_columns(&cols(&hit, &["id"]), 2).unwrap());
    }

    #[test]
    fn empty_set_matches_nothing() {
        let s = schema();
        let set = PkSet::new(&s, &["id".to_string()]).unwrap();
        assert!(set.is_empty());
        let target = batch(vec![Some("a")], vec![Some(1)]);
        assert_eq!(set.contains_rows(&target).unwrap(), vec![false]);
        assert!(!set
            .contains_any_columns(&cols(&target, &["id"]), 1)
            .unwrap());
    }

    #[test]
    fn key_hashes_are_scheme_1_hashes_of_the_inserted_keys() {
        let s = schema();
        let pks = vec!["id".to_string(), "tenant".to_string()];
        let mut set = PkSet::new(&s, &pks).unwrap();
        let b1 = batch(
            vec![Some("b"), Some("a"), None, Some("b")],
            vec![Some(2), Some(1), Some(1), Some(2)],
        );
        let b2 = batch(vec![Some("a"), Some("c")], vec![Some(1), None]);
        set.insert_columns(&cols(&b1, &["id", "tenant"]), 4)
            .unwrap();
        set.insert_columns(&cols(&b2, &["id", "tenant"]), 2)
            .unwrap();

        let hasher = KeyHasher::new(&[DataType::Utf8, DataType::Int64]).unwrap();
        let keys = batch(vec![Some("a"), Some("b")], vec![Some(1), Some(2)]);
        let mut want = Vec::new();
        hasher
            .hash_columns(&cols(&keys, &["id", "tenant"]), 2, &mut want)
            .unwrap();
        want.sort_unstable();
        assert_eq!(*set.sorted_key_hashes().unwrap(), *want);
        assert!(set.hasher().persistable());

        // The probe hands out the same hashes for every matchable row, duplicates included.
        let mut probed = Vec::new();
        let hit = set
            .probe_columns(&cols(&b1, &["id", "tenant"]), 4, Some(&mut probed))
            .unwrap();
        assert!(hit);
        let mut hashed = Vec::new();
        set.hash_columns(&cols(&b1, &["id", "tenant"]), 4, &mut hashed)
            .unwrap();
        assert_eq!(probed, hashed);
        assert_eq!(probed.len(), 3);
        assert!(set.approx_bytes() >= 2 * (48 + 8));
    }

    #[test]
    fn tracked_matches_count_distinct_keys_and_reset_on_insert() {
        let s = schema();
        let mut set = PkSet::new(&s, &["id".to_string()]).unwrap();
        let ids: Vec<String> = (0..130).map(|i| format!("k{i}")).collect();
        let src = batch(
            ids.iter().map(|s| Some(s.as_str())).collect(),
            vec![Some(1); 130],
        );
        set.insert_columns(&cols(&src, &["id"]), 130).unwrap();
        assert_eq!(set.matched_keys(), 0, "untracked");
        set.contains_rows(&batch(vec![Some("k0")], vec![Some(1)]))
            .unwrap();
        assert_eq!(
            set.matched_keys(),
            0,
            "matches before tracking are not counted"
        );

        set.track_matches();
        // Keys on both sides of word boundaries, a key matched twice, a miss and a NULL.
        let target = batch(
            vec![
                Some("k0"),
                Some("k63"),
                Some("k64"),
                Some("k129"),
                Some("k64"),
                Some("nope"),
                None,
            ],
            vec![Some(1); 7],
        );
        assert_eq!(
            set.contains_rows(&target).unwrap(),
            vec![true, true, true, true, true, false, false]
        );
        assert_eq!(set.matched_keys(), 4);
        // The probe never counts: it does not replace rows.
        assert!(set.contains_any_columns(&cols(&src, &["id"]), 130).unwrap());
        assert_eq!(set.matched_keys(), 4);

        let more = batch(vec![Some("new")], vec![Some(1)]);
        set.insert_columns(&cols(&more, &["id"]), 1).unwrap();
        assert_eq!(set.matched_keys(), 0, "an insert ends tracking");
    }

    #[test]
    fn sorted_hashes_follow_later_inserts() {
        let s = schema();
        let mut set = PkSet::new(&s, &["id".to_string()]).unwrap();
        set.insert_columns(&cols(&batch(vec![Some("a")], vec![Some(1)]), &["id"]), 1)
            .unwrap();
        assert_eq!(set.sorted_key_hashes().unwrap().len(), 1);
        set.insert_columns(&cols(&batch(vec![Some("b")], vec![Some(1)]), &["id"]), 1)
            .unwrap();
        assert_eq!(set.sorted_key_hashes().unwrap().len(), 2);
    }

    #[test]
    fn missing_pk_column_is_a_schema_mismatch() {
        let s = schema();
        let err = match PkSet::new(&s, &["nope".to_string()]) {
            Err(e) => e,
            Ok(_) => panic!("expected an error for a missing PK column"),
        };
        assert!(matches!(err, Error::SchemaMismatch(_)));
    }

    #[test]
    fn a_set_without_hashes_matches_the_same_and_refuses_hash_lookups() {
        let s = schema();
        let pks = ["id".to_string(), "tenant".to_string()];
        let src = batch(
            vec![Some("a"), Some("b"), None, Some("a")],
            vec![Some(1), Some(2), Some(3), Some(1)],
        );
        let mut hashed = PkSet::new(&s, &pks).unwrap();
        let mut exact = PkSet::with_hashes(&s, &pks, false).unwrap();
        let n = src.num_rows();
        assert_eq!(
            hashed
                .insert_columns(&cols(&src, &["id", "tenant"]), n)
                .unwrap(),
            exact
                .insert_columns(&cols(&src, &["id", "tenant"]), n)
                .unwrap(),
        );
        assert_eq!(
            (hashed.len(), hashed.null_pk_rows),
            (exact.len(), exact.null_pk_rows)
        );
        let probe = batch(vec![Some("b"), Some("c")], vec![Some(2), Some(2)]);
        assert_eq!(
            hashed.contains_rows(&probe).unwrap(),
            exact.contains_rows(&probe).unwrap()
        );
        assert!(hashed.sorted_key_hashes().is_some());
        // An empty list would read as "no source key", so a hashless set gives none.
        assert!(exact.sorted_key_hashes().is_none());
    }

    #[test]
    fn match_tracking_works_on_a_set_built_without_hashes() {
        let s = schema();
        let pks = ["id".to_string(), "tenant".to_string()];
        let ids: Vec<String> = (0..130).map(|i| format!("k{i}")).collect();
        let src = batch(
            ids.iter().map(|k| Some(k.as_str())).collect(),
            vec![Some(1); ids.len()],
        );
        let mut set = PkSet::with_hashes(&s, &pks, false).unwrap();
        set.insert_columns(&cols(&src, &["id", "tenant"]), src.num_rows())
            .unwrap();
        set.track_matches();
        // Keys on both sides of the 64-key word boundaries, and the last key.
        let probe = batch(
            vec![
                Some("k0"),
                Some("k63"),
                Some("k64"),
                Some("k129"),
                Some("nope"),
            ],
            vec![Some(1); 5],
        );
        assert_eq!(
            set.contains_rows(&probe).unwrap(),
            vec![true, true, true, true, false]
        );
        assert_eq!(set.matched_keys(), 4);
    }
}
