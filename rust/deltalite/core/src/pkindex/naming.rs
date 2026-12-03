//! Segment ids and the UUIDv8 data file names that carry them.
//!
//! A reader must find a file's segment from the file path alone (no LIST, and delta-rs
//! exposes no Add tags), so the file id itself encodes it. The 128 UUID bits, MSB first:
//!
//! | bits      | content                       |
//! |-----------|-------------------------------|
//! | 0..16     | magic `0xD17E`                |
//! | 16..48    | segment bits 0..32            |
//! | 48..52    | version nibble `8`            |
//! | 52..64    | segment bits 32..44           |
//! | 64..66    | variant `0b10` (RFC 9562)     |
//! | 66..104   | segment bits 44..82           |
//! | 104..128  | file ordinal (24 bits)        |
//!
//! The file name keeps delta-rs's `part-00000-<uuid>-c000<.codec>.parquet` shape. Files of
//! other writers carry v4 ids and never parse.

use std::fmt;

use object_store::path::Path;
use uuid::Uuid;

use super::FORMAT_DIR;
use crate::errors::{Error, Result};

/// Number of random bits in a segment id.
pub const SEGMENT_BITS: u32 = 82;
/// Exclusive upper bound of a file ordinal.
pub const MAX_ORDINAL: u32 = 1 << 24;
/// Hex digits of a rendered segment id (84 bits; the top two are zero).
pub const SEGMENT_HEX_LEN: usize = 21;
/// Bytes of a segment id in a segment footer (88 bits; the top six are zero).
pub const SEGMENT_BYTES: usize = 11;
/// File extension of a segment object.
pub const SEGMENT_EXT: &str = ".dpki";

const MAGIC: u128 = 0xD17E;
const SEGMENT_MASK: u128 = (1 << SEGMENT_BITS) - 1;
const HI_BITS: u32 = 32;
const MID_BITS: u32 = 12;
const LO_BITS: u32 = 38;

/// The 82-bit id of one segment object. Rendered as 21 lowercase hex characters.
#[derive(Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct SegmentId(u128);

impl SegmentId {
    /// A fresh id from the random bits of a v4 UUID (the version nibble and the variant
    /// bits are fixed in a v4 UUID, so they are skipped).
    pub fn random() -> Self {
        let v = Uuid::new_v4().as_u128();
        let top = v >> (128 - 20);
        let low = v & ((1 << 62) - 1);
        Self((top << 62) | low)
    }

    /// The id with the given value; `None` when it does not fit in 82 bits.
    pub fn from_u128(value: u128) -> Option<Self> {
        (value <= SEGMENT_MASK).then_some(Self(value))
    }

    pub fn as_u128(self) -> u128 {
        self.0
    }

    pub fn to_hex(self) -> String {
        format!("{:021x}", self.0)
    }

    /// Parses exactly 21 lowercase hex characters whose value fits in 82 bits.
    pub fn from_hex(s: &str) -> Option<Self> {
        if s.len() != SEGMENT_HEX_LEN || !s.bytes().all(is_lower_hex) {
            return None;
        }
        u128::from_str_radix(s, 16).ok().and_then(Self::from_u128)
    }

    /// Big-endian bytes for the segment footer.
    pub fn as_bytes(self) -> [u8; SEGMENT_BYTES] {
        let all = self.0.to_be_bytes();
        let mut out = [0u8; SEGMENT_BYTES];
        out.copy_from_slice(&all[16 - SEGMENT_BYTES..]);
        out
    }

    /// Inverse of [`SegmentId::as_bytes`]; `None` when a bit above the 82 is set.
    pub fn from_bytes(bytes: [u8; SEGMENT_BYTES]) -> Option<Self> {
        let mut all = [0u8; 16];
        all[16 - SEGMENT_BYTES..].copy_from_slice(&bytes);
        Self::from_u128(u128::from_be_bytes(all))
    }
}

impl fmt::Display for SegmentId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:021x}", self.0)
    }
}

impl fmt::Debug for SegmentId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "SegmentId({self})")
    }
}

fn is_lower_hex(b: u8) -> bool {
    b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
}

/// The UUIDv8 file id of data file `ordinal` of `segment`.
pub fn file_uuid(segment: SegmentId, ordinal: u32) -> Result<Uuid> {
    if ordinal >= MAX_ORDINAL {
        return Err(Error::Generic(format!(
            "pk index file ordinal {ordinal} does not fit in 24 bits"
        )));
    }
    let s = segment.0;
    let hi = s >> (MID_BITS + LO_BITS);
    let mid = (s >> LO_BITS) & ((1 << MID_BITS) - 1);
    let lo = s & ((1 << LO_BITS) - 1);
    let v = (MAGIC << 112)
        | (hi << 80)
        | (8 << 76)
        | (mid << 64)
        | (0b10 << 62)
        | (lo << 24)
        | u128::from(ordinal);
    Ok(Uuid::from_bytes(v.to_be_bytes()))
}

/// The segment and ordinal a UUID encodes; `None` for any other UUID.
pub fn parse_file_uuid(uuid: &Uuid) -> Option<(SegmentId, u32)> {
    let v = uuid.as_u128();
    if v >> 112 != MAGIC || (v >> 76) & 0xF != 8 || (v >> 62) & 0b11 != 0b10 {
        return None;
    }
    let hi = (v >> 80) & ((1 << HI_BITS) - 1);
    let mid = (v >> 64) & ((1 << MID_BITS) - 1);
    let lo = (v >> 24) & ((1 << LO_BITS) - 1);
    let segment = SegmentId((hi << (MID_BITS + LO_BITS)) | (mid << LO_BITS) | lo);
    let ordinal = (v & u128::from(MAX_ORDINAL - 1)) as u32;
    Some((segment, ordinal))
}

/// The segment and ordinal named by a data file path, from its last component only.
///
/// The name must be `part-<digits>-<lowercase hyphenated uuid>-c000[.<codec>].parquet`.
/// The name holds no character that percent-encoding changes, so an encoded and a
/// decoded path give the same answer.
pub fn parse_data_file(path: &str) -> Option<(SegmentId, u32)> {
    let name = path.rsplit('/').next()?;
    let rest = name.strip_prefix("part-")?;
    let dash = rest.find('-')?;
    let (digits, rest) = rest.split_at(dash);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let rest = &rest[1..];
    let uuid_text = rest.get(..36)?;
    let rest = rest[36..].strip_prefix("-c000")?;
    let codec = rest.strip_suffix(".parquet")?;
    if !codec.is_empty() {
        let codec = codec.strip_prefix('.')?;
        if codec.is_empty()
            || !codec
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
        {
            return None;
        }
    }
    parse_file_uuid(&parse_hyphenated_lower(uuid_text)?)
}

/// Strict `8-4-4-4-12` lowercase form; `Uuid::parse_str` also accepts other forms.
fn parse_hyphenated_lower(text: &str) -> Option<Uuid> {
    let bytes = text.as_bytes();
    if bytes.len() != 36 {
        return None;
    }
    for (i, &b) in bytes.iter().enumerate() {
        let ok = match i {
            8 | 13 | 18 | 23 => b == b'-',
            _ => is_lower_hex(b),
        };
        if !ok {
            return None;
        }
    }
    Uuid::try_parse(text).ok()
}

/// Path of a segment object relative to the table root.
pub fn segment_path(segment: SegmentId) -> Path {
    Path::from(format!("{FORMAT_DIR}/{segment}{SEGMENT_EXT}"))
}

/// The segment a path under the table root names; `None` for any other object.
pub fn parse_segment_path(path: &Path) -> Option<SegmentId> {
    let rest = path.as_ref().strip_prefix(FORMAT_DIR)?.strip_prefix('/')?;
    SegmentId::from_hex(rest.strip_suffix(SEGMENT_EXT)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ALL_ONES: u128 = (1 << 82) - 1;

    fn segments() -> Vec<SegmentId> {
        let mut out = vec![
            SegmentId::from_u128(0).unwrap(),
            SegmentId::from_u128(1).unwrap(),
            SegmentId::from_u128(ALL_ONES).unwrap(),
            SegmentId::from_u128(1 << 81).unwrap(),
            SegmentId::from_u128(0x2aa_aaaa_aaaa_aaaa_aaaa).unwrap(),
            SegmentId::from_u128(0x155_5555_5555_5555_5555).unwrap(),
        ];
        out.extend((0..64).map(|_| SegmentId::random()));
        out
    }

    fn name(uuid: &str) -> String {
        format!("part-00000-{uuid}-c000.snappy.parquet")
    }

    #[test]
    fn segment_id_round_trips_through_hex_bytes_and_uuid() {
        for seg in segments() {
            let hex = seg.to_hex();
            assert_eq!(hex.len(), SEGMENT_HEX_LEN);
            assert_eq!(hex, seg.to_string());
            assert_eq!(SegmentId::from_hex(&hex), Some(seg));
            assert_eq!(SegmentId::from_bytes(seg.as_bytes()), Some(seg));
            assert_eq!(parse_segment_path(&segment_path(seg)), Some(seg));
            for ordinal in [0, 1, 2, 0xABCDEF, MAX_ORDINAL - 1] {
                let uuid = file_uuid(seg, ordinal).unwrap();
                assert_eq!(uuid.get_version_num(), 8, "{uuid}");
                assert_eq!(uuid.get_variant(), uuid::Variant::RFC4122, "{uuid}");
                assert!(uuid.to_string().starts_with("d17e"), "{uuid}");
                assert_eq!(parse_file_uuid(&uuid), Some((seg, ordinal)));
                let path = format!("p=1/{}", name(&uuid.to_string()));
                assert_eq!(parse_data_file(&path), Some((seg, ordinal)), "{path}");
            }
        }
    }

    #[test]
    fn edge_segments_render_as_expected() {
        assert_eq!(
            SegmentId::from_u128(0).unwrap().to_hex(),
            "000000000000000000000"
        );
        assert_eq!(
            SegmentId::from_u128(ALL_ONES).unwrap().to_hex(),
            "3ffffffffffffffffffff"
        );
        assert_eq!(SegmentId::from_u128(ALL_ONES + 1), None);
        assert_eq!(
            file_uuid(SegmentId::from_u128(0).unwrap(), 0)
                .unwrap()
                .to_string(),
            "d17e0000-0000-8000-8000-000000000000"
        );
        assert_eq!(
            file_uuid(SegmentId::from_u128(ALL_ONES).unwrap(), MAX_ORDINAL - 1)
                .unwrap()
                .to_string(),
            "d17effff-ffff-8fff-bfff-ffffffffffff"
        );
        assert_eq!(
            segment_path(SegmentId::from_u128(ALL_ONES).unwrap()).as_ref(),
            "_deltalite_pk_index/v1/3ffffffffffffffffffff.dpki"
        );
    }

    #[test]
    fn random_segments_differ_and_use_all_82_bits() {
        let mut seen = std::collections::HashSet::new();
        let mut or = 0u128;
        let mut and = ALL_ONES;
        for _ in 0..512 {
            let seg = SegmentId::random();
            assert!(seg.as_u128() <= ALL_ONES);
            assert!(seen.insert(seg));
            or |= seg.as_u128();
            and &= seg.as_u128();
        }
        assert_eq!(or, ALL_ONES, "every bit is set by some id");
        assert_eq!(and, 0, "every bit is clear in some id");
    }

    #[test]
    fn ordinal_of_24_bits_or_more_is_rejected() {
        let seg = SegmentId::random();
        for ordinal in [MAX_ORDINAL, MAX_ORDINAL + 1, u32::MAX] {
            assert!(file_uuid(seg, ordinal).is_err(), "{ordinal}");
        }
    }

    #[test]
    fn from_hex_and_from_bytes_reject_invalid_input() {
        let cases = [
            "",
            "00000000000000000000",   // 20 chars
            "0000000000000000000000", // 22 chars
            "400000000000000000000",  // bit 83 set
            "ffffffffffffffffffffff",
            "3FFFFFFFFFFFFFFFFFFFF", // uppercase
            "00000000000000000000g",
            "+0000000000000000000a",
            "00000000000000000000 ",
        ];
        for case in cases {
            assert_eq!(SegmentId::from_hex(case), None, "{case:?}");
        }
        let mut bytes = [0u8; SEGMENT_BYTES];
        bytes[0] = 0b0000_0100; // bit 83 of 88
        assert_eq!(SegmentId::from_bytes(bytes), None);
        bytes[0] = 0b1000_0000;
        assert_eq!(SegmentId::from_bytes(bytes), None);
        bytes[0] = 0b0000_0011;
        assert!(SegmentId::from_bytes(bytes).is_some());
    }

    #[test]
    fn parse_data_file_table() {
        let seg = SegmentId::from_u128(0x1_2345_6789_abcd_ef01_2345).unwrap();
        let good = file_uuid(seg, 7).unwrap().to_string();
        let v4 = Uuid::new_v4().to_string();
        let mut bytes = *file_uuid(seg, 7).unwrap().as_bytes();
        bytes[0] = 0xD1;
        bytes[1] = 0x7F;
        let wrong_magic = Uuid::from_bytes(bytes).to_string();
        let mut bytes = *file_uuid(seg, 7).unwrap().as_bytes();
        bytes[6] = (bytes[6] & 0x0F) | 0x70;
        let wrong_version = Uuid::from_bytes(bytes).to_string();
        let mut bytes = *file_uuid(seg, 7).unwrap().as_bytes();
        bytes[8] = (bytes[8] & 0x3F) | 0xC0;
        let wrong_variant = Uuid::from_bytes(bytes).to_string();
        let mut bytes = *file_uuid(seg, 7).unwrap().as_bytes();
        bytes[8] &= 0x3F;
        let ncs_variant = Uuid::from_bytes(bytes).to_string();
        let upper = good.to_uppercase();
        let simple = good.replace('-', "");
        let braced = format!("{{{good}}}");

        let ok = Some((seg, 7));
        let cases: Vec<(String, Option<(SegmentId, u32)>)> = vec![
            (name(&good), ok),
            (format!("part-00000-{good}-c000.parquet"), ok),
            (format!("part-00000-{good}-c000.zstd.parquet"), ok),
            (format!("part-00000-{good}-c000.lz4raw.parquet"), ok),
            (format!("part-00000-{good}-c000.gz.parquet"), ok),
            (format!("part-1-{good}-c000.parquet"), ok),
            (format!("part-00123-{good}-c000.parquet"), ok),
            (format!("p=1/{}", name(&good)), ok),
            (format!("a/b/c=x/{}", name(&good)), ok),
            (format!("part-00000=x/{}", name(&good)), ok),
            (format!("part-{good}/{}", name(&good)), ok),
            (format!("p=a%2Fb/{}", name(&good)), ok),
            (format!("p=a b/{}", name(&good)), ok),
            (format!("p=%C3%A9/{}", name(&good)), ok),
            (format!("p=é/{}", name(&good)), ok),
            (format!("s3://b/t/p=1/{}", name(&good)), ok),
            (format!("s3://bucket/{}", name(&good)), ok),
            (format!("file:///tmp/t/{}", name(&good)), ok),
            (format!("/abs/{}", name(&good)), ok),
            (name(&v4), None),
            (name(&wrong_magic), None),
            (name(&wrong_version), None),
            (name(&wrong_variant), None),
            (name(&ncs_variant), None),
            (name(&upper), None),
            (format!("part-00000-{simple}-c000.parquet"), None),
            (format!("part-00000-{braced}-c000.parquet"), None),
            (format!("{}/", name(&good)), None),
            (format!("{}/x.parquet", name(&good)), None),
            (format!("{}.crc", name(&good)), None),
            (format!(".{}.crc", name(&good)), None),
            (format!("part-00000-{good}-c001.parquet"), None),
            (format!("part-00000-{good}-c000.Snappy.parquet"), None),
            (format!("part-00000-{good}-c000..parquet"), None),
            (format!("part-00000-{good}-c000.snappy.parquet.tmp"), None),
            (format!("part-00000-{good}-c000.a.b.parquet"), None),
            (format!("part-00000-{good}-c000snappy.parquet"), None),
            (format!("part-00000-{good}-c000"), None),
            (format!("part-00000-{good}.parquet"), None),
            (format!("part--{good}-c000.parquet"), None),
            (format!("part-0a-{good}-c000.parquet"), None),
            (format!("part-+1-{good}-c000.parquet"), None),
            (format!("part-00000-00000-{good}-c000.parquet"), None),
            (format!("part-{good}-c000.parquet"), None),
            (format!("Part-00000-{good}-c000.parquet"), None),
            (format!("xpart-00000-{good}-c000.parquet"), None),
            (format!("part-00000-{good}x-c000.parquet"), None),
            (format!("part-00000-{}-c000.parquet", &good[..35]), None),
            (format!("part-00000-{good}-c000.parquet/"), None),
            ("part-00000-".to_string(), None),
            ("part-".to_string(), None),
            ("part-00000-é-c000.parquet".to_string(), None),
            (
                "part-00000-ééééééééééééééééééé-c000.parquet".to_string(),
                None,
            ),
            (String::new(), None),
            ("/".to_string(), None),
            (format!("{}?x=1", name(&good)), None),
        ];
        for (path, want) in cases {
            assert_eq!(parse_data_file(&path), want, "{path:?}");
        }
    }

    #[test]
    fn parse_segment_path_table() {
        let seg = SegmentId::from_u128(0x3_abcd_ef00_0000_0000_0001).unwrap();
        let hex = seg.to_hex();
        let cases: Vec<(String, Option<SegmentId>)> = vec![
            (format!("_deltalite_pk_index/v1/{hex}.dpki"), Some(seg)),
            (format!("_deltalite_pk_index/v1/{hex}.dpki.tmp"), None),
            (format!("_deltalite_pk_index/v1/{hex}"), None),
            (format!("_deltalite_pk_index/v2/{hex}.dpki"), None),
            (format!("_deltalite_pk_index/{hex}.dpki"), None),
            (format!("_deltalite_pk_index/v1/x/{hex}.dpki"), None),
            (format!("t/_deltalite_pk_index/v1/{hex}.dpki"), None),
            (
                format!("_deltalite_pk_index/v1/{}.dpki", hex.to_uppercase()),
                None,
            ),
            ("_deltalite_pk_index/v1/.dpki".to_string(), None),
            ("_deltalite_pk_index/v1".to_string(), None),
            ("_deltalite_pk_index/v1x/a.dpki".to_string(), None),
        ];
        for (path, want) in cases {
            assert_eq!(
                parse_segment_path(&Path::from(path.as_str())),
                want,
                "{path}"
            );
        }
    }
}
