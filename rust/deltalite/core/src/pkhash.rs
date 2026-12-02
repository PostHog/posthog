//! Hash scheme 1 of primary-key tuples: one 64-bit hash per matchable PK tuple, used by
//! [`crate::pkset::PkSet`], the probe cache and the persisted PK index.
//!
//! Persisted hashes must not change across Rust, arrow or deltalite releases, so they
//! cannot come from `DefaultHasher` or from arrow-row bytes (both may change between
//! versions). Scheme 1 hashes its own canonical encoding with `XxHash64` instead: for each
//! PK component, in PK order, a class tag byte followed by the value bytes, taken from the
//! column already cast to the table schema's PK type.
//!
//! | class    | types                                              | tag  | value bytes             |
//! |----------|----------------------------------------------------|------|-------------------------|
//! | `int`    | Int8/16/32/64                                      | 0x01 | i64 LE                  |
//! | `uint`   | UInt8/16/32/64                                     | 0x02 | u64 LE                  |
//! | `str`    | Utf8, LargeUtf8, Utf8View                          | 0x03 | u64 LE length, bytes    |
//! | `bin`    | Binary, LargeBinary, BinaryView, FixedSizeBinary   | 0x04 | u64 LE length, bytes    |
//! | `bool`   | Boolean                                            | 0x05 | one byte 0/1            |
//! | `date32` | Date32                                             | 0x06 | i64 LE days             |
//! | `date64` | Date64                                             | 0x07 | i64 LE ms               |
//! | `ts`     | Timestamp(unit, tz)                                | 0x08 | i64 LE                  |
//! | `dec`    | Decimal32/64/128/256(p, s)                         | 0x09 | i256 LE, sign-extended  |
//!
//! Values widen to one width per class, so an Int32 → Int64 or decimal precision change
//! keeps every hash. The unit, timezone and scale are not in the value bytes; they are in
//! the key signature ([`persisted_signature`]), so a change to them invalidates entries.
//!
//! Every other PK type (floats, nested, intervals, times, dictionaries, ...) runs in
//! row-bytes mode: `XxHash64` over arrow-row bytes. Those hashes are fine in memory but
//! not stable, so [`KeyHasher::persistable`] is false and the PK index is off for the
//! table.
//!
//! The contract with `PkSet`'s exact match: for rows of the same table types, equal
//! arrow-row bytes give equal hashes. A row with a NULL in any component is not
//! matchable: it is never hashed and never matches.

use arrow_array::cast::AsArray;
use arrow_array::types::{
    Date32Type, Date64Type, Decimal128Type, Decimal256Type, Decimal32Type, Decimal64Type,
    Int16Type, Int32Type, Int64Type, Int8Type, TimestampMicrosecondType, TimestampMillisecondType,
    TimestampNanosecondType, TimestampSecondType, UInt16Type, UInt32Type, UInt64Type, UInt8Type,
};
use arrow_array::{
    Array, ArrayRef, BinaryArray, BinaryViewArray, BooleanArray, FixedSizeBinaryArray,
    LargeBinaryArray, LargeStringArray, StringArray, StringViewArray,
};
use arrow_buffer::{i256, NullBuffer};
use arrow_row::{RowConverter, SortField};
use arrow_schema::{DataType, TimeUnit};
use twox_hash::XxHash64;

use crate::errors::{Error, Result};

/// Seed of every scheme-1 key hash ("pkindex1").
pub const PK_HASH_SEED: u64 = 0x706b_696e_6465_7831;
/// Seed of the persisted key signature ("pksig_v1").
pub const PK_SIG_SEED: u64 = 0x706b_7369_675f_7631;
/// Seed of the in-memory-only signature of a row-bytes hasher ("rowbytes").
const ROW_BYTES_SIG_SEED: u64 = 0x726f_7762_7974_6573;
/// Seed of [`index_derived_signature`].
const INDEX_DERIVED_SEED: u64 = 0x6978_6465_7269_7665;
/// Id of the encoding this module implements. A change to any hash requires a new id.
pub const HASH_SCHEME: u16 = 1;

const TAG_INT: u8 = 0x01;
const TAG_UINT: u8 = 0x02;
const TAG_STR: u8 = 0x03;
const TAG_BIN: u8 = 0x04;
const TAG_BOOL: u8 = 0x05;
const TAG_DATE32: u8 = 0x06;
const TAG_DATE64: u8 = 0x07;
const TAG_TS: u8 = 0x08;
const TAG_DEC: u8 = 0x09;

/// The signature class string of a persistable PK type, `None` for any other type.
fn class_label(t: &DataType) -> Option<String> {
    Some(match t {
        DataType::Int8 | DataType::Int16 | DataType::Int32 | DataType::Int64 => "int".into(),
        DataType::UInt8 | DataType::UInt16 | DataType::UInt32 | DataType::UInt64 => "uint".into(),
        DataType::Utf8 | DataType::LargeUtf8 | DataType::Utf8View => "str".into(),
        DataType::Binary
        | DataType::LargeBinary
        | DataType::BinaryView
        | DataType::FixedSizeBinary(_) => "bin".into(),
        DataType::Boolean => "bool".into(),
        DataType::Date32 => "date32".into(),
        DataType::Date64 => "date64".into(),
        DataType::Timestamp(unit, tz) => {
            let unit = match unit {
                TimeUnit::Second => "s",
                TimeUnit::Millisecond => "ms",
                TimeUnit::Microsecond => "us",
                TimeUnit::Nanosecond => "ns",
            };
            format!("ts:{unit}:{}", tz.as_deref().unwrap_or(""))
        }
        DataType::Decimal32(_, s)
        | DataType::Decimal64(_, s)
        | DataType::Decimal128(_, s)
        | DataType::Decimal256(_, s) => format!("dec:{s}"),
        _ => return None,
    })
}

/// Signature of the scheme-1 key encoding of a table, stored with every index block.
///
/// An index entry is used only under an equal signature, so everything that changes what
/// a stored hash means is in it: the PK names in order, each PK's class (with unit,
/// timezone or scale) and the partition column. `None` when any PK type is not
/// persistable.
pub fn persisted_signature(
    primary_keys: &[String],
    pk_types: &[DataType],
    partition_col: Option<&str>,
) -> Option<u64> {
    if primary_keys.len() != pk_types.len() {
        return None;
    }
    let mut buf = SigBuf::new(b"pkindex-sig-v1", primary_keys.len());
    for (name, t) in primary_keys.iter().zip(pk_types) {
        buf.field(name.as_bytes());
        buf.field(class_label(t)?.as_bytes());
    }
    buf.partition(partition_col);
    Some(XxHash64::oneshot(PK_SIG_SEED, &buf.0))
}

/// The bytes a signature hashes. Every field is length-prefixed and the field count leads,
/// so two different key definitions never give the same bytes, whatever characters the
/// column names hold.
struct SigBuf(Vec<u8>);

impl SigBuf {
    fn new(domain: &[u8], fields: usize) -> Self {
        let mut buf = Self(Vec::with_capacity(64));
        buf.field(domain);
        buf.0.extend_from_slice(&(fields as u64).to_le_bytes());
        buf
    }

    fn field(&mut self, bytes: &[u8]) {
        self.0
            .extend_from_slice(&(bytes.len() as u64).to_le_bytes());
        self.0.extend_from_slice(bytes);
    }

    fn partition(&mut self, col: Option<&str>) {
        match col {
            None => self.0.push(0),
            Some(c) => {
                self.0.push(1);
                self.field(c.as_bytes());
            }
        }
    }
}

/// Probe-cache signature for key hashes that came from the PK index and no probe or write
/// in this process checked: entries the index decided and entries carried between
/// segments. Only mode `On`, which trusts the index anyway, looks them up, so a `Shadow`
/// or `Off` call can never decide a file from them without reading it.
pub(crate) fn index_derived_signature(signature: u64) -> u64 {
    XxHash64::oneshot(INDEX_DERIVED_SEED, &signature.to_le_bytes())
}

/// Signature of the key hashes the probe cache stores: [`persisted_signature`] when the
/// types are persistable, else one over the exact types with another domain and seed, so
/// that a row-bytes entry never passes for a scheme-1 one.
pub(crate) fn cache_signature(
    primary_keys: &[String],
    pk_types: &[DataType],
    partition_col: Option<&str>,
) -> u64 {
    if let Some(sig) = persisted_signature(primary_keys, pk_types, partition_col) {
        return sig;
    }
    let mut buf = SigBuf::new(b"rowbytes-sig", primary_keys.len());
    for (name, t) in primary_keys.iter().zip(pk_types) {
        buf.field(name.as_bytes());
        buf.field(format!("{t:?}").as_bytes());
    }
    buf.partition(partition_col);
    XxHash64::oneshot(ROW_BYTES_SIG_SEED, &buf.0)
}

/// One PK column, downcast once per call.
enum Col<'a> {
    I8(u8, &'a [i8]),
    I16(u8, &'a [i16]),
    I32(u8, &'a [i32]),
    I64(u8, &'a [i64]),
    U8(&'a [u8]),
    U16(&'a [u16]),
    U32(&'a [u32]),
    U64(&'a [u64]),
    Str(&'a StringArray),
    LargeStr(&'a LargeStringArray),
    StrView(&'a StringViewArray),
    Bin(&'a BinaryArray),
    LargeBin(&'a LargeBinaryArray),
    BinView(&'a BinaryViewArray),
    FixedBin(&'a FixedSizeBinaryArray),
    Bool(&'a BooleanArray),
    D32(&'a [i32]),
    D64(&'a [i64]),
    D128(&'a [i128]),
    D256(&'a [i256]),
}

impl<'a> Col<'a> {
    /// Downcast `a` for the canonical encoding; `a` must have a persistable type.
    fn new(a: &'a dyn Array) -> Option<Self> {
        Some(match a.data_type() {
            DataType::Int8 => Col::I8(TAG_INT, a.as_primitive::<Int8Type>().values()),
            DataType::Int16 => Col::I16(TAG_INT, a.as_primitive::<Int16Type>().values()),
            DataType::Int32 => Col::I32(TAG_INT, a.as_primitive::<Int32Type>().values()),
            DataType::Int64 => Col::I64(TAG_INT, a.as_primitive::<Int64Type>().values()),
            DataType::UInt8 => Col::U8(a.as_primitive::<UInt8Type>().values()),
            DataType::UInt16 => Col::U16(a.as_primitive::<UInt16Type>().values()),
            DataType::UInt32 => Col::U32(a.as_primitive::<UInt32Type>().values()),
            DataType::UInt64 => Col::U64(a.as_primitive::<UInt64Type>().values()),
            DataType::Utf8 => Col::Str(a.as_string::<i32>()),
            DataType::LargeUtf8 => Col::LargeStr(a.as_string::<i64>()),
            DataType::Utf8View => Col::StrView(a.as_string_view()),
            DataType::Binary => Col::Bin(a.as_binary::<i32>()),
            DataType::LargeBinary => Col::LargeBin(a.as_binary::<i64>()),
            DataType::BinaryView => Col::BinView(a.as_binary_view()),
            DataType::FixedSizeBinary(_) => Col::FixedBin(a.as_fixed_size_binary()),
            DataType::Boolean => Col::Bool(a.as_boolean()),
            DataType::Date32 => Col::I32(TAG_DATE32, a.as_primitive::<Date32Type>().values()),
            DataType::Date64 => Col::I64(TAG_DATE64, a.as_primitive::<Date64Type>().values()),
            DataType::Timestamp(TimeUnit::Second, _) => {
                Col::I64(TAG_TS, a.as_primitive::<TimestampSecondType>().values())
            }
            DataType::Timestamp(TimeUnit::Millisecond, _) => Col::I64(
                TAG_TS,
                a.as_primitive::<TimestampMillisecondType>().values(),
            ),
            DataType::Timestamp(TimeUnit::Microsecond, _) => Col::I64(
                TAG_TS,
                a.as_primitive::<TimestampMicrosecondType>().values(),
            ),
            DataType::Timestamp(TimeUnit::Nanosecond, _) => {
                Col::I64(TAG_TS, a.as_primitive::<TimestampNanosecondType>().values())
            }
            DataType::Decimal32(..) => Col::D32(a.as_primitive::<Decimal32Type>().values()),
            DataType::Decimal64(..) => Col::D64(a.as_primitive::<Decimal64Type>().values()),
            DataType::Decimal128(..) => Col::D128(a.as_primitive::<Decimal128Type>().values()),
            DataType::Decimal256(..) => Col::D256(a.as_primitive::<Decimal256Type>().values()),
            _ => return None,
        })
    }

    /// Append row `i`'s tag and value bytes to `buf`.
    #[inline]
    fn encode(&self, i: usize, buf: &mut Vec<u8>) {
        match *self {
            Col::I8(tag, v) => put_fixed(buf, tag, &i64::from(v[i]).to_le_bytes()),
            Col::I16(tag, v) => put_fixed(buf, tag, &i64::from(v[i]).to_le_bytes()),
            Col::I32(tag, v) => put_fixed(buf, tag, &i64::from(v[i]).to_le_bytes()),
            Col::I64(tag, v) => put_fixed(buf, tag, &v[i].to_le_bytes()),
            Col::U8(v) => put_fixed(buf, TAG_UINT, &u64::from(v[i]).to_le_bytes()),
            Col::U16(v) => put_fixed(buf, TAG_UINT, &u64::from(v[i]).to_le_bytes()),
            Col::U32(v) => put_fixed(buf, TAG_UINT, &u64::from(v[i]).to_le_bytes()),
            Col::U64(v) => put_fixed(buf, TAG_UINT, &v[i].to_le_bytes()),
            Col::Str(a) => put_var(buf, TAG_STR, a.value(i).as_bytes()),
            Col::LargeStr(a) => put_var(buf, TAG_STR, a.value(i).as_bytes()),
            Col::StrView(a) => put_var(buf, TAG_STR, a.value(i).as_bytes()),
            Col::Bin(a) => put_var(buf, TAG_BIN, a.value(i)),
            Col::LargeBin(a) => put_var(buf, TAG_BIN, a.value(i)),
            Col::BinView(a) => put_var(buf, TAG_BIN, a.value(i)),
            Col::FixedBin(a) => put_var(buf, TAG_BIN, a.value(i)),
            Col::Bool(a) => put_fixed(buf, TAG_BOOL, &[u8::from(a.value(i))]),
            Col::D32(v) => put_fixed(
                buf,
                TAG_DEC,
                &i256::from_i128(i128::from(v[i])).to_le_bytes(),
            ),
            Col::D64(v) => put_fixed(
                buf,
                TAG_DEC,
                &i256::from_i128(i128::from(v[i])).to_le_bytes(),
            ),
            Col::D128(v) => put_fixed(buf, TAG_DEC, &i256::from_i128(v[i]).to_le_bytes()),
            Col::D256(v) => put_fixed(buf, TAG_DEC, &v[i].to_le_bytes()),
        }
    }
}

#[inline]
fn put_fixed(buf: &mut Vec<u8>, tag: u8, bytes: &[u8]) {
    buf.push(tag);
    buf.extend_from_slice(bytes);
}

#[inline]
fn put_var(buf: &mut Vec<u8>, tag: u8, bytes: &[u8]) {
    buf.push(tag);
    buf.extend_from_slice(&(bytes.len() as u64).to_le_bytes());
    buf.extend_from_slice(bytes);
}

/// Hashes PK tuples with scheme 1, or with arrow-row bytes when a PK type has no
/// canonical encoding.
#[derive(Debug)]
pub struct KeyHasher {
    types: Vec<DataType>,
    /// `Some` in row-bytes mode.
    row_converter: Option<RowConverter>,
}

impl KeyHasher {
    /// A hasher for PK columns of `pk_types`, the TABLE schema's PK types in PK order.
    pub fn new(pk_types: &[DataType]) -> Result<Self> {
        if pk_types.is_empty() {
            return Err(Error::Generic("primary_keys must not be empty".into()));
        }
        let row_converter = if pk_types.iter().all(|t| class_label(t).is_some()) {
            None
        } else {
            let fields = pk_types.iter().map(|t| SortField::new(t.clone())).collect();
            Some(
                RowConverter::new(fields)
                    .map_err(|e| Error::Generic(format!("row converter: {e}")))?,
            )
        };
        Ok(Self {
            types: pk_types.to_vec(),
            row_converter,
        })
    }

    /// Whether the hashes are scheme 1 and may be persisted.
    pub fn persistable(&self) -> bool {
        self.row_converter.is_none()
    }

    /// The PK types this hasher was built for.
    pub fn types(&self) -> &[DataType] {
        &self.types
    }

    /// Append the hash of every matchable row (no NULL component) of `cols`, in row
    /// order. `cols` are the PK columns in PK order, of exactly the types the hasher was
    /// built for; any other type is an error, never a silently different hash.
    pub fn hash_columns(
        &self,
        cols: &[ArrayRef],
        num_rows: usize,
        out: &mut Vec<u64>,
    ) -> Result<()> {
        self.for_each_row(cols, num_rows, |h| {
            if let Some(h) = h {
                out.push(h);
            }
        })
    }

    /// The hash of each row of `cols`, `None` for a row with a NULL component.
    pub fn hash_rows(&self, cols: &[ArrayRef], num_rows: usize) -> Result<Vec<Option<u64>>> {
        let mut out = Vec::with_capacity(num_rows);
        self.for_each_row(cols, num_rows, |h| out.push(h))?;
        Ok(out)
    }

    fn check(&self, cols: &[ArrayRef], num_rows: usize) -> Result<()> {
        if cols.len() != self.types.len() {
            return Err(Error::Generic(format!(
                "key hasher: {} PK columns given, {} expected",
                cols.len(),
                self.types.len()
            )));
        }
        for (c, t) in cols.iter().zip(&self.types) {
            if c.data_type() != t {
                return Err(Error::SchemaMismatch(format!(
                    "key hasher: PK column of type {} given, {t} expected",
                    c.data_type()
                )));
            }
            if c.len() < num_rows {
                return Err(Error::Generic(format!(
                    "key hasher: PK column has {} rows, {num_rows} expected",
                    c.len()
                )));
            }
        }
        Ok(())
    }

    fn for_each_row(
        &self,
        cols: &[ArrayRef],
        num_rows: usize,
        mut f: impl FnMut(Option<u64>),
    ) -> Result<()> {
        self.check(cols, num_rows)?;
        if num_rows == 0 {
            return Ok(());
        }
        let nulls: Vec<&NullBuffer> = cols
            .iter()
            .filter_map(|c| c.nulls())
            .filter(|n| n.null_count() > 0)
            .collect();
        let matchable = |i: usize| nulls.iter().all(|n| n.is_valid(i));

        if let Some(converter) = &self.row_converter {
            let rows = converter
                .convert_columns(cols)
                .map_err(|e| Error::Generic(format!("row encode: {e}")))?;
            for i in 0..num_rows {
                f(matchable(i).then(|| XxHash64::oneshot(PK_HASH_SEED, rows.row(i).as_ref())));
            }
            return Ok(());
        }

        let typed: Vec<Col<'_>> = cols
            .iter()
            .map(|c| {
                Col::new(c.as_ref()).ok_or_else(|| {
                    Error::Generic(format!(
                        "key hasher: no canonical encoding for {}",
                        c.data_type()
                    ))
                })
            })
            .collect::<Result<_>>()?;
        let mut buf = Vec::with_capacity(64);
        for i in 0..num_rows {
            if !matchable(i) {
                f(None);
                continue;
            }
            buf.clear();
            for c in &typed {
                c.encode(i, &mut buf);
            }
            f(Some(XxHash64::oneshot(PK_HASH_SEED, &buf)));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::sync::Arc;

    use arrow_array::{
        BinaryArray, BooleanArray, Date32Array, Date64Array, Decimal128Array, Decimal256Array,
        Decimal32Array, Decimal64Array, FixedSizeBinaryArray, Float64Array, Int32Array, Int64Array,
        Int8Array, StringArray, TimestampMicrosecondArray, TimestampMillisecondArray,
        TimestampNanosecondArray, TimestampSecondArray, UInt64Array, UInt8Array,
    };
    use arrow_cast::cast;
    use proptest::prelude::*;

    use super::*;

    fn hasher(types: &[DataType]) -> KeyHasher {
        KeyHasher::new(types).unwrap()
    }

    fn rows(cols: &[ArrayRef]) -> Vec<Option<u64>> {
        let types: Vec<DataType> = cols.iter().map(|c| c.data_type().clone()).collect();
        hasher(&types).hash_rows(cols, cols[0].len()).unwrap()
    }

    fn one(cols: &[ArrayRef]) -> u64 {
        rows(cols)[0].unwrap()
    }

    fn utf8(v: &[&str]) -> ArrayRef {
        Arc::new(StringArray::from(v.to_vec()))
    }

    fn i64s(v: &[i64]) -> ArrayRef {
        Arc::new(Int64Array::from(v.to_vec()))
    }

    fn dec128(v: i128, p: u8, s: i8) -> ArrayRef {
        Arc::new(
            Decimal128Array::from(vec![v])
                .with_precision_and_scale(p, s)
                .unwrap(),
        )
    }

    fn pks(names: &[&str]) -> Vec<String> {
        names.iter().map(|s| s.to_string()).collect()
    }

    fn utc() -> Option<Arc<str>> {
        Some("UTC".into())
    }

    /// Golden vectors of scheme 1. These hashes are persisted in PK index segments, so a
    /// change to any of them breaks every stored index: it needs a new `HASH_SCHEME`, never
    /// an edit of the expected values.
    /// The pinned persisted signature of the spec example below.
    const PINNED_SIGNATURE: u64 = 0x1c1e_798f_5333_112c;

    fn push_field(spec: &mut Vec<u8>, b: &[u8]) {
        spec.extend_from_slice(&(b.len() as u64).to_le_bytes());
        spec.extend_from_slice(b);
    }

    fn golden_inputs() -> Vec<(&'static str, Vec<ArrayRef>)> {
        vec![
            ("int64 0", vec![i64s(&[0])]),
            ("int64 -1", vec![i64s(&[-1])]),
            ("int64 min", vec![i64s(&[i64::MIN])]),
            ("int64 max", vec![i64s(&[i64::MAX])]),
            ("int8 -7", vec![Arc::new(Int8Array::from(vec![-7i8]))]),
            (
                "uint64 max",
                vec![Arc::new(UInt64Array::from(vec![u64::MAX]))],
            ),
            ("uint8 7", vec![Arc::new(UInt8Array::from(vec![7u8]))]),
            ("utf8 empty", vec![utf8(&[""])]),
            ("utf8 ascii", vec![utf8(&["user_42"])]),
            ("utf8 unicode", vec![utf8(&["héllo 世界 🦔"])]),
            (
                "binary",
                vec![Arc::new(BinaryArray::from(vec![&b"\x00\xffab"[..]]))],
            ),
            (
                "fixed binary",
                vec![Arc::new(
                    FixedSizeBinaryArray::try_from_iter(vec![vec![1u8, 2, 3, 4]].into_iter())
                        .unwrap(),
                )],
            ),
            (
                "bool false",
                vec![Arc::new(BooleanArray::from(vec![false]))],
            ),
            ("bool true", vec![Arc::new(BooleanArray::from(vec![true]))]),
            ("date32", vec![Arc::new(Date32Array::from(vec![19_000]))]),
            (
                "date64",
                vec![Arc::new(Date64Array::from(vec![1_641_600_000_000i64]))],
            ),
            (
                "ts us utc",
                vec![Arc::new(
                    TimestampMicrosecondArray::from(vec![1_700_000_000_123_456i64])
                        .with_timezone("UTC"),
                )],
            ),
            (
                "ts ns naive",
                vec![Arc::new(TimestampNanosecondArray::from(vec![-1i64]))],
            ),
            ("dec128 -12.34", vec![dec128(-1234, 10, 2)]),
            ("dec128 0", vec![dec128(0, 38, 0)]),
            (
                "dec256 big negative",
                vec![Arc::new(
                    Decimal256Array::from(vec![i256::from_i128(i128::MIN) * i256::from_i128(3)])
                        .with_precision_and_scale(76, 4)
                        .unwrap(),
                )],
            ),
            ("composite str,str", vec![utf8(&["ab"]), utf8(&["c"])]),
            ("composite str,int", vec![utf8(&["tenant"]), i64s(&[42])]),
            (
                "composite int,str,bool",
                vec![
                    i64s(&[-3]),
                    utf8(&["x"]),
                    Arc::new(BooleanArray::from(vec![true])),
                ],
            ),
        ]
    }

    const GOLDEN: &[(&str, u64)] = &[
        ("int64 0", 0xc0bc_3e28_1de9_67c9),
        ("int64 -1", 0x823e_ac9b_d752_68d5),
        ("int64 min", 0xd4c2_4a5c_b131_7a84),
        ("int64 max", 0xe8b6_061e_a924_db25),
        ("int8 -7", 0x7ec2_96ca_4040_0afb),
        ("uint64 max", 0x9e66_df3a_ce32_04fc),
        ("uint8 7", 0x060c_3baa_329e_f15a),
        ("utf8 empty", 0x679a_0f99_fe51_0981),
        ("utf8 ascii", 0x3be3_085f_49b0_fe0f),
        ("utf8 unicode", 0x1cb7_3664_6966_8cf0),
        ("binary", 0xba46_a460_21e4_4b82),
        ("fixed binary", 0xe35b_e3e5_7cc5_108a),
        ("bool false", 0xb82a_4d89_5e3d_be85),
        ("bool true", 0x19ca_957f_8cb8_956c),
        ("date32", 0xa585_eb80_265b_392c),
        ("date64", 0xce30_7540_a438_cce2),
        ("ts us utc", 0x7071_30e2_d043_40bd),
        ("ts ns naive", 0x7cde_a9c3_0d35_ea26),
        ("dec128 -12.34", 0xf354_9895_c8b8_2c40),
        ("dec128 0", 0x31d0_f76f_86b6_2168),
        ("dec256 big negative", 0x3f78_f89f_768d_6aeb),
        ("composite str,str", 0x62e7_1c31_24fe_876c),
        ("composite str,int", 0x185e_4f63_2549_8078),
        ("composite int,str,bool", 0x9cb9_7456_0499_ae66),
    ];

    #[test]
    fn golden_vectors_pin_the_encoding() {
        let got: Vec<(&str, u64)> = golden_inputs()
            .into_iter()
            .map(|(name, cols)| (name, one(&cols)))
            .collect();
        assert_eq!(got.as_slice(), GOLDEN);
    }

    #[test]
    fn encoding_matches_the_spec_bytes() {
        fn spec(parts: &[&[u8]]) -> u64 {
            XxHash64::oneshot(PK_HASH_SEED, &parts.concat())
        }
        let len = |n: u64| n.to_le_bytes();
        let mut dec = (-1234i128).to_le_bytes().to_vec();
        dec.extend_from_slice(&[0xff; 16]);
        let cases: Vec<(&str, Vec<ArrayRef>, u64)> = vec![
            (
                "int",
                vec![i64s(&[-1])],
                spec(&[&[0x01], &(-1i64).to_le_bytes()]),
            ),
            (
                "uint",
                vec![Arc::new(UInt8Array::from(vec![7u8]))],
                spec(&[&[0x02], &7u64.to_le_bytes()]),
            ),
            (
                "str,str",
                vec![utf8(&["ab"]), utf8(&["c"])],
                spec(&[&[0x03], &len(2), b"ab", &[0x03], &len(1), b"c"]),
            ),
            (
                "bin",
                vec![Arc::new(BinaryArray::from(vec![&b"\x00\xffab"[..]]))],
                spec(&[&[0x04], &len(4), b"\x00\xffab"]),
            ),
            (
                "bool",
                vec![Arc::new(BooleanArray::from(vec![true]))],
                spec(&[&[0x05, 1]]),
            ),
            (
                "date32",
                vec![Arc::new(Date32Array::from(vec![-3]))],
                spec(&[&[0x06], &(-3i64).to_le_bytes()]),
            ),
            (
                "date64",
                vec![Arc::new(Date64Array::from(vec![86_400_000i64]))],
                spec(&[&[0x07], &86_400_000i64.to_le_bytes()]),
            ),
            (
                "ts",
                vec![Arc::new(
                    TimestampSecondArray::from(vec![-5i64]).with_timezone("UTC"),
                )],
                spec(&[&[0x08], &(-5i64).to_le_bytes()]),
            ),
            ("dec", vec![dec128(-1234, 10, 2)], spec(&[&[0x09], &dec])),
        ];
        for (name, cols, want) in cases {
            assert_eq!(one(&cols), want, "{name}");
        }
    }

    #[test]
    fn rows_with_a_null_component_are_skipped() {
        let cols: Vec<ArrayRef> = vec![
            Arc::new(StringArray::from(vec![
                Some("tenant"),
                None,
                Some("b"),
                Some("tenant"),
            ])),
            Arc::new(Int64Array::from(vec![Some(42), Some(1), None, Some(42)])),
        ];
        let h = hasher(&[DataType::Utf8, DataType::Int64]);
        let per_row = h.hash_rows(&cols, 4).unwrap();
        let golden = 0x185e_4f63_2549_8078; // "composite str,int"
        assert_eq!(per_row, vec![Some(golden), None, None, Some(golden)]);
        let mut out = vec![7];
        h.hash_columns(&cols, 4, &mut out).unwrap();
        assert_eq!(out, vec![7, golden, golden]);
    }

    #[test]
    fn components_do_not_run_into_each_other() {
        let differ: Vec<(&str, Vec<ArrayRef>, Vec<ArrayRef>)> = vec![
            (
                "ab|c vs a|bc",
                vec![utf8(&["ab"]), utf8(&["c"])],
                vec![utf8(&["a"]), utf8(&["bc"])],
            ),
            (
                "|abc vs abc|",
                vec![utf8(&[""]), utf8(&["abc"])],
                vec![utf8(&["abc"]), utf8(&[""])],
            ),
            (
                "int 5 vs uint 5",
                vec![i64s(&[5])],
                vec![Arc::new(UInt64Array::from(vec![5u64]))],
            ),
            (
                "str vs bin",
                vec![utf8(&["ab"])],
                vec![Arc::new(BinaryArray::from(vec![&b"ab"[..]]))],
            ),
            (
                "date64 vs ts ms",
                vec![Arc::new(Date64Array::from(vec![1000i64]))],
                vec![Arc::new(TimestampMillisecondArray::from(vec![1000i64]))],
            ),
            (
                "int -1 vs uint max",
                vec![i64s(&[-1])],
                vec![Arc::new(UInt64Array::from(vec![u64::MAX]))],
            ),
            (
                "1,2 vs 2,1",
                vec![i64s(&[1]), i64s(&[2])],
                vec![i64s(&[2]), i64s(&[1])],
            ),
        ];
        for (name, a, b) in differ {
            assert_ne!(one(&a), one(&b), "{name}");
        }
    }

    #[test]
    fn widening_and_storage_changes_keep_the_hash() {
        let same: Vec<(&str, ArrayRef, Vec<DataType>)> = vec![
            (
                "signed ints",
                Arc::new(Int8Array::from(vec![-5i8, 0, 127])),
                vec![DataType::Int16, DataType::Int32, DataType::Int64],
            ),
            (
                "unsigned ints",
                Arc::new(UInt8Array::from(vec![0u8, 5, 255])),
                vec![DataType::UInt16, DataType::UInt32, DataType::UInt64],
            ),
            (
                "strings",
                utf8(&["", "a", "héllo 🦔", "a string longer than twelve bytes"]),
                vec![DataType::LargeUtf8, DataType::Utf8View],
            ),
            (
                "binaries",
                Arc::new(BinaryArray::from(vec![&b"abc"[..], b"\x00\x00\x00"])),
                vec![
                    DataType::LargeBinary,
                    DataType::BinaryView,
                    DataType::FixedSizeBinary(3),
                ],
            ),
            (
                "decimals",
                Arc::new(
                    Decimal32Array::from(vec![-1234, 0, 99_999])
                        .with_precision_and_scale(9, 2)
                        .unwrap(),
                ),
                vec![
                    DataType::Decimal64(18, 2),
                    DataType::Decimal128(10, 2),
                    DataType::Decimal128(38, 2),
                    DataType::Decimal256(40, 2),
                    DataType::Decimal256(76, 2),
                ],
            ),
        ];
        for (name, base, targets) in same {
            let want = rows(std::slice::from_ref(&base));
            for t in targets {
                let col = cast(&base, &t).unwrap();
                assert_eq!(col.data_type(), &t);
                assert_eq!(rows(&[col]), want, "{name} as {t}");
            }
        }
        // The timezone is in the signature, not in the value bytes.
        let ts = TimestampMicrosecondArray::from(vec![-1i64, 0, 1_700_000_000_000_000]);
        let naive: ArrayRef = Arc::new(ts.clone());
        for tz in ["UTC", "+02:00"] {
            let aware: ArrayRef = Arc::new(ts.clone().with_timezone(tz));
            assert_eq!(rows(&[aware]), rows(std::slice::from_ref(&naive)), "{tz}");
        }
        // Int32 5 and Int64 5, Decimal128(10,2) and Decimal128(38,2), spelled out.
        assert_eq!(
            one(&[Arc::new(Int32Array::from(vec![5]))]),
            one(&[i64s(&[5])])
        );
        assert_eq!(one(&[dec128(-1234, 10, 2)]), one(&[dec128(-1234, 38, 2)]));
        let d256: ArrayRef = Arc::new(
            Decimal256Array::from(vec![i256::from_i128(-1234)])
                .with_precision_and_scale(50, 2)
                .unwrap(),
        );
        assert_eq!(one(&[d256]), one(&[dec128(-1234, 38, 2)]));
    }

    #[test]
    fn persistable_follows_the_type_classes() {
        let cases: Vec<(DataType, bool)> = vec![
            (DataType::Int16, true),
            (DataType::UInt32, true),
            (DataType::Utf8View, true),
            (DataType::FixedSizeBinary(16), true),
            (DataType::Boolean, true),
            (DataType::Date32, true),
            (DataType::Date64, true),
            (DataType::Timestamp(TimeUnit::Nanosecond, utc()), true),
            (DataType::Decimal256(76, 10), true),
            (DataType::Float64, false),
            (DataType::Float32, false),
            (DataType::Time64(TimeUnit::Microsecond), false),
            (
                DataType::Dictionary(Box::new(DataType::Int32), Box::new(DataType::Utf8)),
                false,
            ),
        ];
        for (t, want) in cases {
            assert_eq!(hasher(std::slice::from_ref(&t)).persistable(), want, "{t}");
            assert_eq!(
                hasher(&[DataType::Int64, t.clone()]).persistable(),
                want,
                "composite with {t}"
            );
            assert_eq!(
                persisted_signature(&pks(&["a"]), std::slice::from_ref(&t), None).is_some(),
                want
            );
        }
        assert!(KeyHasher::new(&[]).is_err());
    }

    #[test]
    fn persisted_signature_is_stable() {
        let sig = persisted_signature(
            &pks(&["id", "ts", "amount"]),
            &[
                DataType::Utf8,
                DataType::Timestamp(TimeUnit::Microsecond, utc()),
                DataType::Decimal128(38, 2),
            ],
            Some("bucket"),
        );
        // The spec bytes: each field length-prefixed (u64 LE), the field count after the
        // domain, and a presence byte before the partition column.
        let mut spec = Vec::new();
        push_field(&mut spec, b"pkindex-sig-v1");
        spec.extend_from_slice(&3u64.to_le_bytes());
        for f in ["id", "str", "ts", "ts:us:UTC", "amount", "dec:2"] {
            push_field(&mut spec, f.as_bytes());
        }
        spec.push(1);
        push_field(&mut spec, b"bucket");
        assert_eq!(sig, Some(XxHash64::oneshot(PK_SIG_SEED, &spec)));
        // Pinned like the hash golden vectors: a change needs a new scheme.
        assert_eq!(sig, Some(PINNED_SIGNATURE));
    }

    #[test]
    fn signatures_never_confuse_names_with_separators() {
        let names = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        // Two int keys against one int key whose name holds the old separators.
        assert_ne!(
            persisted_signature(
                &names(&["a", "b"]),
                &[DataType::Int64, DataType::Int64],
                None
            ),
            persisted_signature(&names(&["a\x1fint|b"]), &[DataType::Int64], None),
        );
        // Row-bytes keys whose names move a separator between them.
        let float_int = [DataType::Float64, DataType::Int64];
        assert_ne!(
            cache_signature(&names(&["a|b", "c"]), &float_int, None),
            cache_signature(&names(&["a", "b|c"]), &float_int, None),
        );
        // A missing partition column differs from one with an empty name.
        assert_ne!(
            persisted_signature(&names(&["a"]), &[DataType::Int64], None),
            persisted_signature(&names(&["a"]), &[DataType::Int64], Some("")),
        );
    }

    #[test]
    fn persisted_signature_tracks_what_changes_the_hashes() {
        let ts = |u, tz: Option<&str>| DataType::Timestamp(u, tz.map(Into::into));
        let base_names = pks(&["id", "ts", "amount"]);
        let base_types = vec![
            DataType::Int32,
            ts(TimeUnit::Microsecond, Some("UTC")),
            DataType::Decimal128(10, 2),
        ];
        let base = persisted_signature(&base_names, &base_types, Some("p")).unwrap();
        let with_types = |i: usize, t: DataType| {
            let mut types = base_types.clone();
            types[i] = t;
            persisted_signature(&base_names, &types, Some("p")).unwrap()
        };

        let kept = [
            ("int32 -> int64", with_types(0, DataType::Int64)),
            ("int32 -> int8", with_types(0, DataType::Int8)),
            (
                "decimal precision",
                with_types(2, DataType::Decimal128(38, 2)),
            ),
            (
                "decimal128 -> decimal256",
                with_types(2, DataType::Decimal256(50, 2)),
            ),
        ];
        for (name, sig) in kept {
            assert_eq!(sig, base, "{name}");
        }

        let changed = [
            ("int -> uint", with_types(0, DataType::UInt32)),
            ("int -> str", with_types(0, DataType::Utf8)),
            (
                "timezone",
                with_types(1, ts(TimeUnit::Microsecond, Some("+01:00"))),
            ),
            (
                "timezone dropped",
                with_types(1, ts(TimeUnit::Microsecond, None)),
            ),
            (
                "unit",
                with_types(1, ts(TimeUnit::Millisecond, Some("UTC"))),
            ),
            ("scale", with_types(2, DataType::Decimal128(10, 3))),
            (
                "pk order",
                persisted_signature(
                    &pks(&["ts", "id", "amount"]),
                    &[
                        base_types[1].clone(),
                        base_types[0].clone(),
                        base_types[2].clone(),
                    ],
                    Some("p"),
                )
                .unwrap(),
            ),
            (
                "pk rename",
                persisted_signature(&pks(&["key", "ts", "amount"]), &base_types, Some("p"))
                    .unwrap(),
            ),
            (
                "partition column",
                persisted_signature(&base_names, &base_types, Some("q")).unwrap(),
            ),
            (
                "no partition column",
                persisted_signature(&base_names, &base_types, None).unwrap(),
            ),
        ];
        for (name, sig) in changed {
            assert_ne!(sig, base, "{name}");
        }

        assert_eq!(
            persisted_signature(
                &pks(&["id", "x"]),
                &[DataType::Int64, DataType::Float64],
                None
            ),
            None
        );
        assert_eq!(
            persisted_signature(&pks(&["id", "x"]), &[DataType::Int64], None),
            None
        );
    }

    #[test]
    fn cache_signature_separates_row_bytes_from_scheme_1() {
        let names = pks(&["id"]);
        assert_eq!(
            cache_signature(&names, &[DataType::Int64], Some("p")),
            persisted_signature(&names, &[DataType::Int64], Some("p")).unwrap()
        );
        let f64_sig = cache_signature(&names, &[DataType::Float64], Some("p"));
        let f32_sig = cache_signature(&names, &[DataType::Float32], Some("p"));
        assert_ne!(f64_sig, f32_sig);
        assert_ne!(f64_sig, cache_signature(&names, &[DataType::Float64], None));
        assert_ne!(
            f64_sig,
            cache_signature(&pks(&["key"]), &[DataType::Float64], Some("p"))
        );
        for t in [DataType::Int64, DataType::UInt64, DataType::Utf8] {
            assert_ne!(f64_sig, cache_signature(&names, &[t], Some("p")));
        }
    }

    #[test]
    fn a_column_of_another_type_is_an_error() {
        let ts_utc = DataType::Timestamp(TimeUnit::Microsecond, utc());
        let cases: Vec<(&str, Vec<DataType>, Vec<ArrayRef>, usize)> = vec![
            (
                "int32 for int64",
                vec![DataType::Int64],
                vec![Arc::new(Int32Array::from(vec![1]))],
                1,
            ),
            (
                "large utf8 for utf8",
                vec![DataType::Utf8],
                vec![cast(&utf8(&["a"]), &DataType::LargeUtf8).unwrap()],
                1,
            ),
            (
                "naive ts for utc ts",
                vec![ts_utc],
                vec![Arc::new(TimestampMicrosecondArray::from(vec![1i64]))],
                1,
            ),
            (
                "decimal precision",
                vec![DataType::Decimal128(38, 2)],
                vec![dec128(1, 10, 2)],
                1,
            ),
            (
                "float32 for float64",
                vec![DataType::Float64],
                vec![cast(&i64s(&[1]), &DataType::Float32).unwrap()],
                1,
            ),
            (
                "too few columns",
                vec![DataType::Int64, DataType::Int64],
                vec![i64s(&[1])],
                1,
            ),
            (
                "too many columns",
                vec![DataType::Int64],
                vec![i64s(&[1]), i64s(&[1])],
                1,
            ),
            ("too few rows", vec![DataType::Int64], vec![i64s(&[1])], 2),
        ];
        for (name, types, cols, n) in cases {
            let h = hasher(&types);
            assert!(h.hash_rows(&cols, n).is_err(), "{name}");
            let mut out = Vec::new();
            assert!(h.hash_columns(&cols, n, &mut out).is_err(), "{name}");
            assert!(out.is_empty(), "{name}");
        }
    }

    #[test]
    fn float_keys_use_row_bytes_consistent_with_arrow_row() {
        let col: ArrayRef = Arc::new(Float64Array::from(vec![
            Some(0.0),
            Some(-0.0),
            Some(f64::NAN),
            Some(f64::NAN),
            Some(-f64::NAN),
            Some(0.0),
            None,
            Some(1.5),
        ]));
        let h = hasher(&[DataType::Float64]);
        assert!(!h.persistable());
        let got = h.hash_rows(std::slice::from_ref(&col), 8).unwrap();
        assert_eq!(got[6], None);
        assert_row_bytes_agree(&[col], &got, false);
        assert_eq!(got[0], got[5]);
        assert_eq!(got[2], got[3]);
    }

    #[test]
    fn sliced_arrays_hash_like_unsliced_ones() {
        let types = prop_types();
        let idx: Vec<Option<u8>> = vec![
            Some(1),
            None,
            Some(2),
            Some(7),
            Some(0),
            None,
            Some(6),
            Some(3),
        ];
        for t in &types {
            let col = make_col(t, &idx);
            let full = rows(&[col.clone(), i64s(&[1, 2, 3, 4, 5, 6, 7, 8])]);
            for (off, len) in [(0, 8), (1, 3), (3, 5), (7, 1), (8, 0)] {
                let sliced = [
                    col.slice(off, len),
                    i64s(&[1, 2, 3, 4, 5, 6, 7, 8]).slice(off, len),
                ];
                let h = hasher(&[t.clone(), DataType::Int64]);
                assert_eq!(
                    h.hash_rows(&sliced, len).unwrap(),
                    full[off..off + len],
                    "{t} {off}+{len}"
                );
            }
        }
    }

    const INTS: [i64; 8] = [0, 1, -1, 5, -128, 127, i64::MIN, i64::MAX];
    const STRS: [&str; 8] = ["", "a", "ab", "b", "bc", "c", "héllo 🦔 and more", "a\u{0}"];
    const FLOATS: [f64; 8] = [
        0.0,
        -0.0,
        f64::NAN,
        -f64::NAN,
        1.5,
        f64::INFINITY,
        -1.5,
        0.1,
    ];

    fn prop_types() -> Vec<DataType> {
        vec![
            DataType::Int8,
            DataType::Int16,
            DataType::Int32,
            DataType::Int64,
            DataType::UInt8,
            DataType::UInt16,
            DataType::UInt32,
            DataType::UInt64,
            DataType::Utf8,
            DataType::LargeUtf8,
            DataType::Utf8View,
            DataType::Binary,
            DataType::LargeBinary,
            DataType::BinaryView,
            DataType::FixedSizeBinary(2),
            DataType::Boolean,
            DataType::Date32,
            DataType::Date64,
            DataType::Timestamp(TimeUnit::Second, None),
            DataType::Timestamp(TimeUnit::Millisecond, utc()),
            DataType::Timestamp(TimeUnit::Microsecond, utc()),
            DataType::Timestamp(TimeUnit::Nanosecond, None),
            DataType::Decimal32(9, 2),
            DataType::Decimal64(18, 2),
            DataType::Decimal128(10, 2),
            DataType::Decimal128(38, 0),
            DataType::Decimal256(76, 3),
            DataType::Float64,
        ]
    }

    /// A column of type `t` whose row `i` is the `idx[i]`-th value of a small domain, so
    /// that random index vectors give many duplicates.
    fn make_col(t: &DataType, idx: &[Option<u8>]) -> ArrayRef {
        let at = |i: u8| INTS[i as usize % INTS.len()];
        let ints = Int64Array::from(idx.iter().map(|o| o.map(at)).collect::<Vec<_>>());
        let strs = StringArray::from(
            idx.iter()
                .map(|o| o.map(|i| STRS[i as usize % STRS.len()]))
                .collect::<Vec<_>>(),
        );
        let small = |i: u8| i64::from(i) - 4;
        match t {
            // Overflowing casts give NULL, which the test then covers as well.
            t if t.is_integer() => cast(&ints, t).unwrap(),
            DataType::Utf8 | DataType::LargeUtf8 | DataType::Utf8View => cast(&strs, t).unwrap(),
            DataType::Binary | DataType::LargeBinary | DataType::BinaryView => {
                cast(&cast(&strs, &DataType::Binary).unwrap(), t).unwrap()
            }
            DataType::FixedSizeBinary(2) => Arc::new(
                FixedSizeBinaryArray::try_from_sparse_iter_with_size(
                    idx.iter().map(|o| o.map(|i| [i % 4, i / 4])),
                    2,
                )
                .unwrap(),
            ),
            DataType::Boolean => Arc::new(BooleanArray::from(
                idx.iter()
                    .map(|o| o.map(|i| i % 2 == 0))
                    .collect::<Vec<_>>(),
            )),
            DataType::Date32 => Arc::new(Date32Array::from(
                idx.iter()
                    .map(|o| o.map(|i| at(i) as i32))
                    .collect::<Vec<_>>(),
            )),
            DataType::Date64 => Arc::new(Date64Array::from(
                idx.iter().map(|o| o.map(at)).collect::<Vec<_>>(),
            )),
            DataType::Timestamp(unit, tz) => {
                let v: Vec<Option<i64>> = idx.iter().map(|o| o.map(at)).collect();
                match unit {
                    TimeUnit::Second => {
                        Arc::new(TimestampSecondArray::from(v).with_timezone_opt(tz.clone()))
                    }
                    TimeUnit::Millisecond => {
                        Arc::new(TimestampMillisecondArray::from(v).with_timezone_opt(tz.clone()))
                    }
                    TimeUnit::Microsecond => {
                        Arc::new(TimestampMicrosecondArray::from(v).with_timezone_opt(tz.clone()))
                    }
                    TimeUnit::Nanosecond => {
                        Arc::new(TimestampNanosecondArray::from(v).with_timezone_opt(tz.clone()))
                    }
                }
            }
            DataType::Decimal32(p, s) => Arc::new(
                Decimal32Array::from(
                    idx.iter()
                        .map(|o| o.map(|i| small(i) as i32))
                        .collect::<Vec<_>>(),
                )
                .with_precision_and_scale(*p, *s)
                .unwrap(),
            ),
            DataType::Decimal64(p, s) => Arc::new(
                Decimal64Array::from(idx.iter().map(|o| o.map(small)).collect::<Vec<_>>())
                    .with_precision_and_scale(*p, *s)
                    .unwrap(),
            ),
            DataType::Decimal128(p, s) => Arc::new(
                Decimal128Array::from(
                    idx.iter()
                        .map(|o| o.map(|i| i128::from(small(i))))
                        .collect::<Vec<_>>(),
                )
                .with_precision_and_scale(*p, *s)
                .unwrap(),
            ),
            DataType::Decimal256(p, s) => Arc::new(
                Decimal256Array::from(
                    idx.iter()
                        .map(|o| {
                            o.map(|i| i256::from_i128(i128::from(at(i))) * i256::from_i128(1 << 70))
                        })
                        .collect::<Vec<_>>(),
                )
                .with_precision_and_scale(*p, *s)
                .unwrap(),
            ),
            DataType::Float64 => Arc::new(Float64Array::from(
                idx.iter()
                    .map(|o| o.map(|i| FLOATS[i as usize % FLOATS.len()]))
                    .collect::<Vec<_>>(),
            )),
            t => panic!("no generator for {t}"),
        }
    }

    /// Equal arrow-row bytes give equal hashes, the matchable rows are exactly the rows
    /// without a NULL component, and (for a canonical hasher) distinct keys give distinct
    /// hashes.
    fn assert_row_bytes_agree(cols: &[ArrayRef], hashes: &[Option<u64>], injective: bool) {
        let fields = cols
            .iter()
            .map(|c| SortField::new(c.data_type().clone()))
            .collect();
        let encoded = RowConverter::new(fields)
            .unwrap()
            .convert_columns(cols)
            .unwrap();
        let mut by_key: HashMap<Vec<u8>, u64> = HashMap::new();
        let mut by_hash: HashMap<u64, Vec<u8>> = HashMap::new();
        for (i, h) in hashes.iter().enumerate() {
            let has_null = cols.iter().any(|c| c.is_null(i));
            assert_eq!(h.is_none(), has_null, "row {i}");
            let Some(h) = *h else { continue };
            let key = encoded.row(i).as_ref().to_vec();
            assert_eq!(
                *by_key.entry(key.clone()).or_insert(h),
                h,
                "equal keys, row {i}"
            );
            if injective {
                assert_eq!(
                    *by_hash.entry(h).or_insert(key.clone()),
                    key,
                    "equal hashes, row {i}"
                );
            }
        }
    }

    fn composite() -> impl Strategy<Value = (Vec<DataType>, Vec<Vec<Option<u8>>>, usize, usize)> {
        let types = prop_types();
        (
            prop::collection::vec(prop::sample::select(types), 1..=3),
            0usize..48,
        )
            .prop_flat_map(|(types, n)| {
                let k = types.len();
                (
                    Just(types),
                    prop::collection::vec(
                        prop::collection::vec(prop::option::weighted(0.9, 0u8..8), n),
                        k,
                    ),
                    0..=n,
                    0..=n,
                )
            })
    }

    proptest! {
        #[test]
        fn hashes_agree_with_arrow_row_equality((types, idx, a, b) in composite()) {
            let n = idx[0].len();
            let cols: Vec<ArrayRef> = types.iter().zip(&idx).map(|(t, ix)| make_col(t, ix)).collect();
            let h = hasher(&types);
            let per_row = h.hash_rows(&cols, n).unwrap();
            prop_assert_eq!(per_row.len(), n);
            assert_row_bytes_agree(&cols, &per_row, h.persistable());

            let mut flat = Vec::new();
            h.hash_columns(&cols, n, &mut flat).unwrap();
            prop_assert_eq!(&flat, &per_row.iter().flatten().copied().collect::<Vec<_>>());

            let (off, len) = (a.min(b), a.max(b) - a.min(b));
            let sliced: Vec<ArrayRef> = cols.iter().map(|c| c.slice(off, len)).collect();
            prop_assert_eq!(h.hash_rows(&sliced, len).unwrap(), per_row[off..off + len].to_vec());
        }
    }
}
