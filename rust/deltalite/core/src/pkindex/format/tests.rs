use std::collections::BTreeMap;

use proptest::prelude::*;

use super::*;

const SIG: u64 = 0x5157_1234_abcd_ef00;

fn seg() -> SegmentId {
    SegmentId::from_u128(0x1_2345_6789_abcd_ef01_2345).unwrap()
}

fn entry(kind: EntryKind, path: &str, file_size: u64, num_rows: u64, hashes: &[u64]) -> Entry {
    Entry {
        kind,
        path: path.to_string(),
        file_size,
        num_rows,
        hashes: hashes.to_vec(),
    }
}

fn written(path: &str, hashes: &[u64]) -> Entry {
    entry(
        EntryKind::Written,
        path,
        1000 + path.len() as u64,
        hashes.len() as u64 + 2,
        hashes,
    )
}

fn value(v: &str) -> Partition {
    Partition::Value(v.to_string())
}

fn build(inputs: &[(Partition, Entry)], max_block_bytes: usize) -> Bytes {
    let mut b = SegmentBuilder::with_limits(seg(), SIG, max_block_bytes, MAX_ENTRY_HASHES);
    for (p, e) in inputs {
        assert!(b.add(p.clone(), e.clone()), "{p} {}", e.path);
    }
    b.finish(1_700_000_000_123)
}

fn decode(bytes: &[u8]) -> FResult<(Footer, Vec<Block>)> {
    decode_segment(bytes, Some(seg()), SIG)
}

/// What the decoded blocks must hold: entries grouped by partition in insertion order,
/// with sorted, deduplicated hashes.
fn expected(inputs: &[(Partition, Entry)]) -> BTreeMap<Partition, Vec<Entry>> {
    let mut out: BTreeMap<Partition, Vec<Entry>> = BTreeMap::new();
    for (p, e) in inputs {
        let mut e = e.clone();
        e.hashes.sort_unstable();
        e.hashes.dedup();
        out.entry(p.clone()).or_default().push(e);
    }
    out
}

fn grouped(blocks: &[Block]) -> BTreeMap<Partition, Vec<Entry>> {
    let mut out: BTreeMap<Partition, Vec<Entry>> = BTreeMap::new();
    for b in blocks {
        out.entry(b.partition.clone())
            .or_default()
            .extend(b.entries.iter().cloned());
    }
    out
}

fn assert_round_trip(inputs: &[(Partition, Entry)], max_block_bytes: usize) -> Vec<Block> {
    let bytes = build(inputs, max_block_bytes);
    let (footer, blocks) = decode(&bytes).unwrap();
    assert_eq!(footer.segment, seg());
    assert_eq!(footer.key_signature, SIG);
    assert_eq!(footer.created_unix_ms, 1_700_000_000_123);
    assert_eq!(footer.blocks.len(), blocks.len());
    for (r, b) in footer.blocks.iter().zip(&blocks) {
        assert_eq!(r.partition, b.partition);
        assert_eq!(r.n_entries as usize, b.entries.len());
        assert_eq!(b.key_signature, SIG);
        assert!(!b.entries.is_empty());
    }
    let partitions: Vec<_> = blocks.iter().map(|b| b.partition.clone()).collect();
    let mut sorted = partitions.clone();
    sorted.sort();
    assert_eq!(partitions, sorted, "blocks are in partition order");
    assert_eq!(grouped(&blocks), expected(inputs));
    blocks
}

/// A segment with two partitions and a few entries, small enough to corrupt bit by bit.
fn small_segment() -> Bytes {
    build(
        &[
            (value("2024-01"), written("p=2024-01/a.parquet", &[9, 1, 5])),
            (
                value("2024-01"),
                entry(EntryKind::Learned, "p=2024-01/b.parquet", 77, 4, &[2]),
            ),
            (Partition::Null, written("p=__HIVE/c.parquet", &[])),
        ],
        MAX_BLOCK_BYTES,
    )
}

/// Recomputes the checksum in the last 8 bytes.
fn reseal(bytes: &mut [u8], seed: u64) {
    let n = bytes.len() - 8;
    let sum = XxHash64::oneshot(seed, &bytes[..n]);
    bytes[n..].copy_from_slice(&sum.to_le_bytes());
}

fn reason<T: fmt::Debug>(r: FResult<T>) -> &'static str {
    r.unwrap_err().reason
}

// Offsets inside an unpartitioned block with one entry whose path is "f".
const B_PART_TAG: usize = 20;
const B_N_ENTRIES: usize = 21;
const B_KIND: usize = 25;
const B_PATH_LEN: usize = 26;
const B_PATH: usize = 30;
const B_NUM_ROWS: usize = B_PATH + 1 + 8;
const B_N_HASHES: usize = B_NUM_ROWS + 8;

fn one_entry_block() -> Vec<u8> {
    encode_block(
        &Partition::Unpartitioned,
        SIG,
        &[entry(EntryKind::Written, "f", 10, 3, &[1, 2])],
    )
}

fn forged_block(patch: impl FnOnce(&mut Vec<u8>)) -> Vec<u8> {
    let mut b = one_entry_block();
    patch(&mut b);
    reseal(&mut b, BLOCK_SEED);
    b
}

// Offsets inside a footer.
const F_VERSION: usize = 8;
const F_SCHEME: usize = 10;
const F_FLAGS: usize = 12;
const F_SEGMENT: usize = 16;
const F_N_BLOCKS: usize = F_SEGMENT + SEGMENT_BYTES + 8 + 8;
const F_FIRST_REF: usize = F_N_BLOCKS + 4;

fn block_ref(partition: Partition, offset: u64, len: u64, n_entries: u32) -> BlockRef {
    BlockRef {
        partition,
        offset,
        len,
        n_entries,
    }
}

#[test]
fn empty_segment_is_valid() {
    let b = SegmentBuilder::new(seg(), SIG);
    assert!(b.is_empty());
    let approx = b.approx_bytes();
    let bytes = b.finish(-5);
    assert_eq!(bytes.len(), MIN_FOOTER_LEN + TRAILER_LEN);
    assert_eq!(approx, bytes.len());
    let (footer, blocks) = decode(&bytes).unwrap();
    assert!(blocks.is_empty());
    assert_eq!(
        footer,
        Footer {
            segment: seg(),
            key_signature: SIG,
            created_unix_ms: -5,
            blocks: vec![],
        }
    );
    assert_eq!(decode_trailer(&bytes).unwrap() as usize, MIN_FOOTER_LEN);
}

#[test]
fn one_partition_round_trips() {
    let inputs = vec![
        (Partition::Unpartitioned, written("a.parquet", &[3, 1, 2])),
        (
            Partition::Unpartitioned,
            written("b.parquet", &[u64::MAX, 0]),
        ),
    ];
    let blocks = assert_round_trip(&inputs, MAX_BLOCK_BYTES);
    assert_eq!(blocks.len(), 1);
}

#[test]
fn many_partitions_round_trip_with_awkward_values() {
    let partitions = [
        Partition::Unpartitioned,
        Partition::Null,
        value(""),
        value("a/b"),
        value("k=v"),
        value("100%"),
        value("%2F"),
        value("with space"),
        value("日本語"),
        value("emoji 🦔"),
        value("__HIVE_DEFAULT_PARTITION__"),
        value("\u{0}nul"),
    ];
    let mut inputs = Vec::new();
    for (i, p) in partitions.iter().enumerate() {
        let i = i as u64;
        inputs.push((
            p.clone(),
            written(&format!("dir {i}/é%20/{i}.parquet"), &[i, i * 7 + 1]),
        ));
        inputs.push((
            p.clone(),
            entry(EntryKind::Learned, &format!("learned-{i}"), i, i + 10, &[]),
        ));
        inputs.push((p.clone(), entry(EntryKind::Written, "", 0, 0, &[])));
    }
    let mut builder = SegmentBuilder::new(seg(), SIG);
    for (p, e) in &inputs {
        assert!(builder.add(p.clone(), e.clone()));
    }
    let approx = builder.approx_bytes();
    let bytes = builder.finish(1);
    assert_eq!(approx, bytes.len(), "approx_bytes is exact without splits");
    let blocks = assert_round_trip(&inputs, MAX_BLOCK_BYTES);
    assert_eq!(blocks.len(), partitions.len());
}

#[test]
fn partition_order_puts_unpartitioned_then_null_then_values() {
    let mut ps = vec![
        value("b"),
        value(""),
        Partition::Null,
        value("a"),
        Partition::Unpartitioned,
    ];
    ps.sort();
    assert_eq!(
        ps,
        vec![
            Partition::Unpartitioned,
            Partition::Null,
            value(""),
            value("a"),
            value("b")
        ]
    );
}

#[test]
fn builder_sorts_and_deduplicates_hashes() {
    let inputs = vec![(
        value("x"),
        entry(
            EntryKind::Written,
            "f",
            1,
            5,
            &[5, 1, 5, 3, 1, u64::MAX, 0, u64::MAX],
        ),
    )];
    let blocks = assert_round_trip(&inputs, MAX_BLOCK_BYTES);
    assert_eq!(blocks[0].entries[0].hashes, vec![0, 1, 3, 5, u64::MAX]);
}

#[test]
fn duplicates_count_once_against_num_rows() {
    let mut b = SegmentBuilder::new(seg(), SIG);
    assert!(b.add(
        value("x"),
        entry(EntryKind::Written, "f", 1, 2, &[7, 7, 7, 9])
    ));
}

#[test]
fn oversized_entries_are_dropped() {
    let mut b = SegmentBuilder::with_limits(seg(), SIG, MAX_BLOCK_BYTES, 3);
    assert!(!b.add(
        value("x"),
        entry(EntryKind::Written, "big", 1, 10, &[1, 2, 3, 4])
    ));
    assert!(b.is_empty());
    assert!(b.add(
        value("x"),
        entry(EntryKind::Written, "ok", 1, 10, &[1, 2, 3, 3, 2])
    ));
    assert!(b.add(
        value("x"),
        entry(EntryKind::Written, "ok3", 1, 10, &[1, 2, 3])
    ));
    let (_, blocks) = decode(&b.finish(0)).unwrap();
    let paths: Vec<_> = blocks[0].entries.iter().map(|e| e.path.as_str()).collect();
    assert_eq!(paths, ["ok", "ok3"]);
}

#[test]
#[cfg_attr(debug_assertions, should_panic(expected = "distinct hashes"))]
fn more_hashes_than_rows_is_refused() {
    let mut b = SegmentBuilder::new(seg(), SIG);
    assert!(!b.add(value("x"), entry(EntryKind::Written, "f", 1, 1, &[1, 2])));
    assert!(b.is_empty());
}

#[test]
fn blocks_split_at_the_cap_and_keep_entry_order() {
    // Each entry is MIN_ENTRY_LEN + 3 (path) + 8 * 4 bytes = 64 bytes.
    let entry_len = MIN_ENTRY_LEN + 3 + 32;
    let overhead = BLOCK_HEADER_LEN + value("p").encoded_len() + 4 + CHECKSUM_LEN;
    let cap = overhead + 2 * entry_len;
    let mut inputs = Vec::new();
    for i in 0..7u64 {
        inputs.push((
            value("p"),
            written(&format!("f{i:02}"), &[i, i + 100, i + 200, i + 300]),
        ));
    }
    inputs.push((value("q"), written("q00", &[1])));
    // Larger than the cap on its own: gets its own block.
    let big: Vec<u64> = (0..100).collect();
    inputs.push((value("r"), written("big", &big)));
    inputs.push((value("r"), written("r01", &[1])));
    let blocks = assert_round_trip(&inputs, cap);
    let shape: Vec<(String, usize)> = blocks
        .iter()
        .map(|b| (b.partition.to_string(), b.entries.len()))
        .collect();
    let p = |s: &str, n| (format!("{s:?}"), n);
    assert_eq!(
        shape,
        vec![
            p("p", 2),
            p("p", 2),
            p("p", 2),
            p("p", 1),
            p("q", 1),
            p("r", 1),
            p("r", 1)
        ]
    );
    let bytes = build(&inputs, cap);
    let (footer, _) = decode(&bytes).unwrap();
    for r in &footer.blocks[..4] {
        assert!(r.len as usize <= cap, "{r:?}");
    }
}

#[test]
fn a_cap_of_zero_still_makes_progress() {
    let inputs: Vec<_> = (0..5u64)
        .map(|i| (Partition::Null, written(&i.to_string(), &[i])))
        .collect();
    let blocks = assert_round_trip(&inputs, 0);
    assert_eq!(blocks.len(), 5);
}

#[test]
fn every_single_bit_flip_is_detected() {
    let bytes = small_segment();
    let original = decode(&bytes).unwrap();
    let mut copy = bytes.to_vec();
    for bit in 0..bytes.len() * 8 {
        copy[bit / 8] ^= 1 << (bit % 8);
        match decode(&copy) {
            Err(_) => {}
            Ok(got) => assert_eq!(got, original, "bit {bit} changed the content"),
        }
        // No byte is unused, so nothing decodes after a flip.
        assert!(decode(&copy).is_err(), "bit {bit} went unnoticed");
        copy[bit / 8] ^= 1 << (bit % 8);
    }
    assert_eq!(decode(&copy).unwrap(), original);
}

#[test]
fn every_byte_value_at_every_position_is_detected() {
    let bytes = small_segment();
    let mut copy = bytes.to_vec();
    for pos in 0..bytes.len() {
        for v in 0..=255u8 {
            if v == bytes[pos] {
                continue;
            }
            copy[pos] = v;
            assert!(decode(&copy).is_err(), "byte {pos} = {v}");
        }
        copy[pos] = bytes[pos];
    }
}

#[test]
fn every_truncation_and_every_shift_is_detected() {
    let bytes = small_segment();
    for n in 0..bytes.len() {
        assert!(decode(&bytes[..n]).is_err(), "prefix of {n}");
        assert!(decode(&bytes[bytes.len() - n..]).is_err(), "suffix of {n}");
    }
    for pad in [1usize, 7, 8, 100] {
        let mut front = vec![0u8; pad];
        front.extend_from_slice(&bytes);
        assert!(decode(&front).is_err(), "{pad} bytes in front");
        let mut back = bytes.to_vec();
        back.extend(std::iter::repeat_n(0u8, pad));
        assert!(decode(&back).is_err(), "{pad} bytes behind");
    }
}

#[test]
fn huge_lengths_fail_without_allocating() {
    let cases: Vec<(&str, Vec<u8>, &str)> = vec![
        (
            "n_entries",
            forged_block(|b| {
                b[B_N_ENTRIES..B_N_ENTRIES + 4].copy_from_slice(&u32::MAX.to_le_bytes())
            }),
            "truncated",
        ),
        (
            "path_len",
            forged_block(|b| {
                b[B_PATH_LEN..B_PATH_LEN + 4].copy_from_slice(&u32::MAX.to_le_bytes())
            }),
            "truncated",
        ),
        (
            "n_hashes = num_rows = u64::MAX",
            forged_block(|b| {
                b[B_NUM_ROWS..B_NUM_ROWS + 8].copy_from_slice(&u64::MAX.to_le_bytes());
                b[B_N_HASHES..B_N_HASHES + 8].copy_from_slice(&u64::MAX.to_le_bytes());
            }),
            "truncated",
        ),
        (
            "n_hashes * 8 overflows",
            forged_block(|b| {
                b[B_NUM_ROWS..B_NUM_ROWS + 8].copy_from_slice(&u64::MAX.to_le_bytes());
                b[B_N_HASHES..B_N_HASHES + 8].copy_from_slice(&(1u64 << 61).to_le_bytes());
            }),
            "truncated",
        ),
        (
            "n_hashes above num_rows",
            forged_block(|b| {
                b[B_N_HASHES..B_N_HASHES + 8].copy_from_slice(&u64::MAX.to_le_bytes())
            }),
            "count",
        ),
        (
            "partition value len",
            {
                let mut b = encode_block(&value("v"), SIG, &[written("f", &[1])]);
                b[B_PART_TAG + 1..B_PART_TAG + 5].copy_from_slice(&u32::MAX.to_le_bytes());
                reseal(&mut b, BLOCK_SEED);
                b
            },
            "truncated",
        ),
    ];
    for (name, bytes, want) in cases {
        assert_eq!(reason(decode_block(&bytes, SIG)), want, "{name}");
    }

    let footer = encode_footer(seg(), SIG, 0, &[]);
    let mut huge_blocks = footer.clone();
    huge_blocks[F_N_BLOCKS..F_N_BLOCKS + 4].copy_from_slice(&u32::MAX.to_le_bytes());
    reseal(&mut huge_blocks, FOOTER_SEED);
    assert_eq!(
        reason(decode_footer(&huge_blocks, None, 1 << 40)),
        "truncated"
    );

    let with_ref = encode_footer(seg(), SIG, 0, &[block_ref(value("v"), 0, 100, 1)]);
    let mut huge_part = with_ref.clone();
    huge_part[F_FIRST_REF + 1..F_FIRST_REF + 5].copy_from_slice(&u32::MAX.to_le_bytes());
    reseal(&mut huge_part, FOOTER_SEED);
    assert_eq!(
        reason(decode_footer(&huge_part, None, 1 << 40)),
        "truncated"
    );

    for (offset, len) in [
        (u64::MAX, 100),
        (0, u64::MAX),
        (u64::MAX, u64::MAX),
        (u64::MAX - 10, 100),
    ] {
        let f = encode_footer(seg(), SIG, 0, &[block_ref(Partition::Null, offset, len, 1)]);
        assert_eq!(
            reason(decode_footer(&f, None, u64::MAX)),
            "bounds",
            "{offset}+{len}"
        );
    }

    let mut object = small_segment().to_vec();
    let n = object.len();
    object[n - 16..n - 12].copy_from_slice(&u32::MAX.to_le_bytes());
    assert_eq!(reason(decode(&object)), "bounds");
    // A footer just over the cap is refused from the trailer, before any read of it.
    let over = u32::try_from(MAX_FOOTER_BYTES + 1).unwrap();
    object[n - 16..n - 12].copy_from_slice(&over.to_le_bytes());
    assert_eq!(reason(decode_trailer(&object)), "bounds");
    let at_cap = u32::try_from(MAX_FOOTER_BYTES).unwrap();
    object[n - 16..n - 12].copy_from_slice(&at_cap.to_le_bytes());
    assert!(decode_trailer(&object).is_ok());
    assert_eq!(reason(decode(&object)), "truncated");
    assert_eq!(reason(decode_footer(&footer, None, 10)), "bounds");
}

#[test]
fn forged_unsorted_or_duplicate_hashes_are_refused() {
    for hashes in [vec![3, 1], vec![2, 2], vec![1, 2, 2, 3], vec![u64::MAX, 0]] {
        let b = encode_block(
            &Partition::Null,
            SIG,
            &[entry(EntryKind::Written, "f", 1, 10, &hashes)],
        );
        assert_eq!(reason(decode_block(&b, SIG)), "unsorted", "{hashes:?}");
    }
}

#[test]
fn forged_more_hashes_than_rows_is_refused() {
    for (rows, hashes) in [(0u64, vec![7u64]), (1, vec![1, 2]), (2, vec![1, 2, 3])] {
        let b = encode_block(
            &Partition::Null,
            SIG,
            &[entry(EntryKind::Learned, "f", 1, rows, &hashes)],
        );
        assert_eq!(reason(decode_block(&b, SIG)), "count", "{rows} {hashes:?}");
    }
}

#[test]
fn wrong_signature_is_refused() {
    let b = one_entry_block();
    assert!(decode_block(&b, SIG).is_ok());
    assert_eq!(reason(decode_block(&b, SIG ^ 1)), "signature");
    assert_eq!(
        reason(decode_segment(&small_segment(), Some(seg()), SIG ^ 1)),
        "signature"
    );
}

#[test]
fn wrong_segment_is_refused() {
    let other = SegmentId::from_u128(seg().as_u128() ^ 1).unwrap();
    let bytes = small_segment();
    assert_eq!(reason(decode_segment(&bytes, Some(other), SIG)), "segment");
    assert!(decode_segment(&bytes, None, SIG).is_ok());

    let mut f = encode_footer(seg(), SIG, 0, &[]);
    f[F_SEGMENT] |= 0x80;
    reseal(&mut f, FOOTER_SEED);
    assert_eq!(reason(decode_footer(&f, None, 1 << 20)), "segment");
}

#[test]
fn unknown_versions_schemes_and_tags_are_refused() {
    let unsealed = |patch: &dyn Fn(&mut Vec<u8>)| {
        let mut b = one_entry_block();
        patch(&mut b);
        b
    };
    let cases: Vec<(&str, Vec<u8>, &str)> = vec![
        ("version", unsealed(&|b| b[8] = 2), "version"),
        ("version 0", unsealed(&|b| b[8] = 0), "version"),
        ("scheme", unsealed(&|b| b[10] = 2), "scheme"),
        ("magic", unsealed(&|b| b[0] = b'X'), "magic"),
        ("entry kind", forged_block(|b| b[B_KIND] = 2), "version"),
        (
            "partition tag",
            forged_block(|b| b[B_PART_TAG] = 3),
            "version",
        ),
        (
            "trailing bytes",
            forged_block(|b| b.insert(b.len() - 8, 0)),
            "bounds",
        ),
        ("path utf8", forged_block(|b| b[B_PATH] = 0xFF), "utf8"),
        ("checksum", unsealed(&|b| b[B_PATH] = b'g'), "checksum"),
        (
            "short",
            one_entry_block()[..MIN_BLOCK_LEN - 1].to_vec(),
            "truncated",
        ),
        ("empty", vec![], "truncated"),
    ];
    for (name, bytes, want) in cases {
        assert_eq!(reason(decode_block(&bytes, SIG)), want, "{name}");
    }
    let mut part = encode_block(&value("é"), SIG, &[]);
    part[B_PART_TAG + 5] = 0xC3;
    part[B_PART_TAG + 6] = 0x28;
    reseal(&mut part, BLOCK_SEED);
    assert_eq!(reason(decode_block(&part, SIG)), "utf8");

    let footer = encode_footer(seg(), SIG, 0, &[]);
    let footer_case = |patch: &dyn Fn(&mut Vec<u8>), seal: bool| {
        let mut f = footer.clone();
        patch(&mut f);
        if seal {
            reseal(&mut f, FOOTER_SEED);
        }
        reason(decode_footer(&f, None, 1 << 20))
    };
    assert_eq!(footer_case(&|f| f[F_VERSION] = 2, false), "version");
    assert_eq!(footer_case(&|f| f[F_SCHEME] = 9, false), "scheme");
    assert_eq!(footer_case(&|f| f[F_FLAGS] = 1, true), "version");
    assert_eq!(footer_case(&|f| f[0] = 0, true), "magic");
    assert_eq!(footer_case(&|f| f[F_N_BLOCKS - 1] ^= 1, false), "checksum");

    let trailer_case = |patch: &dyn Fn(&mut [u8; TRAILER_LEN])| {
        let mut t = encode_trailer(MIN_FOOTER_LEN);
        patch(&mut t);
        reason(decode_trailer(&t))
    };
    assert_eq!(trailer_case(&|t| t[4] = 2), "version");
    assert_eq!(trailer_case(&|t| t[6] = 1), "version");
    assert_eq!(trailer_case(&|t| t[15] = 0), "magic");
    assert_eq!(trailer_case(&|t| t[0] = 0), "bounds");
    assert_eq!(reason(decode_trailer(&[0u8; 15])), "truncated");
    assert_eq!(
        decode_trailer(&encode_trailer(MIN_FOOTER_LEN)).unwrap() as usize,
        MIN_FOOTER_LEN
    );
}

#[test]
fn forged_block_refs_out_of_place_are_refused() {
    let object_len = 10_000;
    let cases: Vec<(&str, Vec<BlockRef>)> = vec![
        (
            "overlap",
            vec![
                block_ref(Partition::Null, 0, 100, 1),
                block_ref(Partition::Null, 50, 100, 1),
            ],
        ),
        (
            "same offset",
            vec![
                block_ref(Partition::Null, 0, 100, 1),
                block_ref(Partition::Null, 0, 100, 1),
            ],
        ),
        (
            "descending",
            vec![
                block_ref(Partition::Null, 500, 100, 1),
                block_ref(Partition::Null, 0, 100, 1),
            ],
        ),
        (
            "past the blocks",
            vec![block_ref(Partition::Null, 9_900, 100, 1)],
        ),
        (
            "past the object",
            vec![block_ref(Partition::Null, 0, 20_000, 1)],
        ),
        (
            "too short",
            vec![block_ref(Partition::Null, 0, MIN_BLOCK_LEN as u64 - 1, 1)],
        ),
        ("empty", vec![block_ref(Partition::Null, 0, 0, 0)]),
    ];
    for (name, refs) in cases {
        let f = encode_footer(seg(), SIG, 0, &refs);
        assert_eq!(
            reason(decode_footer(&f, None, object_len)),
            "bounds",
            "{name}"
        );
    }
    let adjacent = vec![
        block_ref(Partition::Null, 0, 100, 1),
        block_ref(Partition::Null, 100, 100, 1),
    ];
    let f = encode_footer(seg(), SIG, 0, &adjacent);
    assert_eq!(
        decode_footer(&f, None, object_len).unwrap().blocks,
        adjacent
    );
    // A footer whose length does not fit the object.
    assert_eq!(reason(decode_footer(&f, None, f.len() as u64)), "bounds");
}

#[test]
fn block_that_disagrees_with_its_ref_is_refused() {
    let block = encode_block(&value("a"), SIG, &[written("f", &[1])]);
    let good = block_ref(value("a"), 0, block.len() as u64, 1);
    assert!(decode_referenced_block(&block, &good, SIG).is_ok());
    let wrong_partition = block_ref(value("b"), 0, block.len() as u64, 1);
    assert_eq!(
        reason(decode_referenced_block(&block, &wrong_partition, SIG)),
        "bounds"
    );
    let wrong_count = block_ref(value("a"), 0, block.len() as u64, 2);
    assert_eq!(
        reason(decode_referenced_block(&block, &wrong_count, SIG)),
        "count"
    );

    // The same mismatch inside a whole object with a valid footer.
    let mut object = block.clone();
    let footer = encode_footer(seg(), SIG, 0, &[wrong_partition]);
    object.extend_from_slice(&footer);
    object.extend_from_slice(&encode_trailer(footer.len()));
    assert_eq!(reason(decode(&object)), "bounds");
}

fn arb_partition() -> impl Strategy<Value = Partition> {
    prop_oneof![
        Just(Partition::Unpartitioned),
        Just(Partition::Null),
        ".{0,6}".prop_map(Partition::Value),
        "[ab]".prop_map(Partition::Value),
    ]
}

fn arb_entry() -> impl Strategy<Value = Entry> {
    (
        any::<bool>(),
        ".{0,16}",
        any::<u64>(),
        prop::collection::vec(prop_oneof![any::<u64>(), 0u64..8], 0..24),
        0u64..1000,
    )
        .prop_map(|(learned, path, file_size, hashes, extra)| Entry {
            kind: if learned {
                EntryKind::Learned
            } else {
                EntryKind::Written
            },
            path,
            file_size,
            num_rows: hashes.len() as u64 + extra,
            hashes,
        })
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(256))]

    #[test]
    fn arbitrary_builder_inputs_round_trip(
        inputs in prop::collection::vec((arb_partition(), arb_entry()), 0..24),
        cap in prop_oneof![Just(MAX_BLOCK_BYTES), 0usize..600],
    ) {
        assert_round_trip(&inputs, cap);
    }

    #[test]
    fn arbitrary_bytes_never_panic(
        bytes in prop::collection::vec(any::<u8>(), 0..600),
        object_len in any::<u64>(),
        sig in prop_oneof![Just(SIG), any::<u64>()],
    ) {
        drop(decode_trailer(&bytes));
        drop(decode_footer(&bytes, None, object_len));
        drop(decode_footer(&bytes, Some(seg()), object_len));
        drop(decode_block(&bytes, sig));
        drop(decode_segment(&bytes, None, sig));
    }

    #[test]
    fn sealed_arbitrary_bodies_never_panic(
        body in prop::collection::vec(any::<u8>(), 0..400),
        object_len in any::<u64>(),
    ) {
        // Valid magic, version, scheme and checksum around random content reaches the
        // field parsers past the checksum.
        let mut block = Vec::new();
        block.extend_from_slice(BLOCK_MAGIC);
        block.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        block.extend_from_slice(&HASH_SCHEME.to_le_bytes());
        block.extend_from_slice(&SIG.to_le_bytes());
        block.extend_from_slice(&body);
        seal(&mut block, BLOCK_SEED);
        drop(decode_block(&block, SIG));

        let mut footer = Vec::new();
        footer.extend_from_slice(FOOTER_MAGIC);
        footer.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        footer.extend_from_slice(&HASH_SCHEME.to_le_bytes());
        footer.extend_from_slice(&0u32.to_le_bytes());
        footer.extend_from_slice(&body);
        seal(&mut footer, FOOTER_SEED);
        drop(decode_footer(&footer, None, object_len));
    }

    #[test]
    fn random_edits_never_change_decoded_content(
        inputs in prop::collection::vec((arb_partition(), arb_entry()), 1..6),
        edits in prop::collection::vec((any::<prop::sample::Index>(), 1u8..=255), 1..4),
    ) {
        let bytes = build(&inputs, 300);
        let original = decode(&bytes).unwrap();
        let mut copy = bytes.to_vec();
        for (index, xor) in edits {
            let at = index.index(copy.len());
            copy[at] ^= xor;
        }
        if let Ok(got) = decode(&copy) {
            prop_assert_eq!(got, original);
        }
    }
}
