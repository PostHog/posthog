use std::sync::atomic::{AtomicU32, Ordering};

use async_trait::async_trait;
use futures::stream::{BoxStream, StreamExt};
use object_store::memory::InMemory;
use object_store::path::Path;
use object_store::{
    GetResult, GetResultPayload, ListResult, MultipartUpload, ObjectMeta, ObjectStoreExt,
    PutMultipartOptions, PutOptions, PutPayload, PutResult,
};

use super::*;
use crate::pkindex::format::{decode_segment, Entry, EntryKind, SegmentBuilder};
use object_store::OBJECT_STORE_COALESCE_DEFAULT;

const SIG: u64 = 0xfeed_beef_0000_0001;

fn seg() -> SegmentId {
    SegmentId::from_u128(0x2_0000_1111_2222_3333_4444).unwrap()
}

fn value(v: &str) -> Partition {
    Partition::Value(v.to_string())
}

fn entry(path: &str, hashes: impl IntoIterator<Item = u64>) -> Entry {
    let hashes: Vec<u64> = hashes.into_iter().collect();
    Entry {
        kind: EntryKind::Written,
        path: path.to_string(),
        file_size: 4096,
        num_rows: hashes.len() as u64 + 1,
        hashes,
    }
}

fn segment(parts: &[(Partition, u64)]) -> Bytes {
    let mut b = SegmentBuilder::new(seg(), SIG);
    for (i, (p, n)) in parts.iter().enumerate() {
        let base = (i as u64) << 32;
        assert!(b.add(p.clone(), entry(&format!("{p}/f{i}"), base..base + n)));
    }
    b.finish(42)
}

fn set(ps: &[Partition]) -> HashSet<Partition> {
    ps.iter().cloned().collect()
}

#[derive(Debug, Clone, Copy)]
enum Mode {
    Pass,
    /// Requests from this index on lose `drop` bytes at their end.
    Truncate {
        from_request: u32,
        drop: usize,
    },
    Fail,
}

/// Counts GET requests; `get_ranges` goes through `object_store`'s default coalescing so
/// every coalesced range is one counted GET, as on S3.
#[derive(Debug)]
struct TestStore {
    inner: Arc<dyn ObjectStore>,
    mode: Mode,
    gets: AtomicU32,
}

impl TestStore {
    fn new(inner: Arc<dyn ObjectStore>, mode: Mode) -> Arc<Self> {
        Arc::new(Self {
            inner,
            mode,
            gets: AtomicU32::new(0),
        })
    }

    fn gets(&self) -> u32 {
        self.gets.load(Ordering::SeqCst)
    }
}

impl std::fmt::Display for TestStore {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "TestStore({})", self.inner)
    }
}

#[async_trait]
impl ObjectStore for TestStore {
    async fn put_opts(
        &self,
        location: &Path,
        payload: PutPayload,
        opts: PutOptions,
    ) -> object_store::Result<PutResult> {
        self.inner.put_opts(location, payload, opts).await
    }

    async fn put_multipart_opts(
        &self,
        location: &Path,
        opts: PutMultipartOptions,
    ) -> object_store::Result<Box<dyn MultipartUpload>> {
        self.inner.put_multipart_opts(location, opts).await
    }

    async fn get_opts(
        &self,
        location: &Path,
        options: GetOptions,
    ) -> object_store::Result<GetResult> {
        let index = self.gets.fetch_add(1, Ordering::SeqCst);
        let drop = match self.mode {
            Mode::Fail => {
                return Err(object_store::Error::Generic {
                    store: "test",
                    source: "injected failure".into(),
                })
            }
            Mode::Truncate { from_request, drop } if index >= from_request => drop,
            _ => 0,
        };
        let result = self.inner.get_opts(location, options).await?;
        let meta = result.meta.clone();
        let range = result.range.clone();
        let attributes = result.attributes.clone();
        let bytes = result.bytes().await?;
        let bytes = bytes.slice(..bytes.len().saturating_sub(drop));
        Ok(GetResult {
            payload: GetResultPayload::Stream(
                futures::stream::once(async move { Ok(bytes) }).boxed(),
            ),
            meta,
            range,
            attributes,
        })
    }

    async fn get_ranges(
        &self,
        location: &Path,
        ranges: &[Range<u64>],
    ) -> object_store::Result<Vec<Bytes>> {
        if let Mode::Truncate { .. } = self.mode {
            // `coalesce_ranges` slices a short coalesced read with an inverted range and
            // panics, so a truncating store answers each range on its own.
            let mut out = Vec::with_capacity(ranges.len());
            for r in ranges {
                out.push(self.get_range(location, r.clone()).await?);
            }
            return Ok(out);
        }
        object_store::coalesce_ranges(
            ranges,
            |r| self.get_range(location, r),
            OBJECT_STORE_COALESCE_DEFAULT,
        )
        .await
    }

    fn delete_stream(
        &self,
        locations: BoxStream<'static, object_store::Result<Path>>,
    ) -> BoxStream<'static, object_store::Result<Path>> {
        self.inner.delete_stream(locations)
    }

    fn list(&self, prefix: Option<&Path>) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
        self.inner.list(prefix)
    }

    async fn list_with_delimiter(&self, prefix: Option<&Path>) -> object_store::Result<ListResult> {
        self.inner.list_with_delimiter(prefix).await
    }

    async fn copy_opts(
        &self,
        from: &Path,
        to: &Path,
        options: object_store::CopyOptions,
    ) -> object_store::Result<()> {
        self.inner.copy_opts(from, to, options).await
    }

    async fn rename_opts(
        &self,
        from: &Path,
        to: &Path,
        options: object_store::RenameOptions,
    ) -> object_store::Result<()> {
        self.inner.rename_opts(from, to, options).await
    }
}

async fn stored(bytes: &Bytes, mode: Mode) -> (Arc<TestStore>, Arc<dyn ObjectStore>) {
    stored_at(seg(), bytes, mode).await
}

async fn stored_at(
    at: SegmentId,
    bytes: &Bytes,
    mode: Mode,
) -> (Arc<TestStore>, Arc<dyn ObjectStore>) {
    let inner: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    inner
        .put(&segment_path(at), PutPayload::from_bytes(bytes.clone()))
        .await
        .unwrap();
    let store = TestStore::new(inner, mode);
    let dyn_store: Arc<dyn ObjectStore> = store.clone();
    (store, dyn_store)
}

fn small() -> Bytes {
    segment(&[
        (Partition::Unpartitioned, 3),
        (Partition::Null, 0),
        (value("a"), 5),
        (value("b"), 2),
    ])
}

fn partitions_of(read: &SegmentRead) -> Vec<Partition> {
    read.blocks.iter().map(|b| b.partition.clone()).collect()
}

#[tokio::test]
async fn small_segment_costs_one_request() {
    let bytes = small();
    let (_, all_blocks) = decode_segment(&bytes, Some(seg()), SIG).unwrap();
    let cases: Vec<(Vec<Partition>, Vec<Partition>)> = vec![
        (
            vec![
                Partition::Unpartitioned,
                Partition::Null,
                value("a"),
                value("b"),
            ],
            vec![
                Partition::Unpartitioned,
                Partition::Null,
                value("a"),
                value("b"),
            ],
        ),
        (vec![value("b"), value("a")], vec![value("a"), value("b")]),
        (vec![Partition::Null], vec![Partition::Null]),
        (vec![value("zzz")], vec![]),
        (vec![], vec![]),
    ];
    for (wanted, want) in cases {
        let (counter, store) = stored(&bytes, Mode::Pass).await;
        let read = read_segment_blocks(&store, seg(), SIG, &set(&wanted))
            .await
            .unwrap();
        assert_eq!(partitions_of(&read), want, "{wanted:?}");
        for block in &read.blocks {
            let original = all_blocks.iter().find(|b| b.partition == block.partition);
            assert_eq!(Some(block), original);
        }
        assert_eq!(read.requests, 1);
        assert_eq!(counter.gets(), 1);
        assert_eq!(read.bytes_read, bytes.len() as u64);
    }
}

#[tokio::test]
async fn whole_segment_read_matches_the_in_memory_decoder() {
    let bytes = small();
    let (_, all_blocks) = decode_segment(&bytes, Some(seg()), SIG).unwrap();
    let (_, store) = stored(&bytes, Mode::Pass).await;
    let read = read_whole_segment(&store, seg(), SIG).await.unwrap();
    assert_eq!(read.blocks, all_blocks);

    let empty = SegmentBuilder::new(seg(), SIG).finish(0);
    let (_, store) = stored(&empty, Mode::Pass).await;
    let read = read_whole_segment(&store, seg(), SIG).await.unwrap();
    assert!(read.blocks.is_empty());
    assert_eq!(read.requests, 1);
}

#[tokio::test]
async fn footer_longer_than_the_tail_costs_one_more_request() {
    let bytes = small();
    for hint in [0, 1, 16, 40] {
        let (counter, store) = stored(&bytes, Mode::Pass).await;
        let read =
            read_segment_blocks_with_hint(&store, seg(), SIG, Some(&set(&[value("a")])), hint)
                .await
                .unwrap();
        assert_eq!(partitions_of(&read), vec![value("a")]);
        // Tail, footer, one block range.
        assert_eq!(read.requests, 3, "hint {hint}");
        assert_eq!(counter.gets(), 3, "hint {hint}");
    }
}

#[tokio::test]
async fn large_segment_fetches_only_wanted_blocks_outside_the_tail() {
    // Each big partition is ~400 KB; the small last partition and the footer fit the tail.
    let bytes = segment(&[
        (value("a"), 50_000),
        (value("b"), 50_000),
        (value("c"), 50_000),
        (value("d"), 10),
    ]);
    assert!(bytes.len() as u64 > 3 * TAIL_HINT);
    let cases: Vec<(Vec<Partition>, u32, u64)> = vec![
        // In the tail: nothing more to fetch.
        (vec![value("d")], 1, TAIL_HINT),
        (vec![value("zzz")], 1, TAIL_HINT),
        (vec![value("b")], 2, TAIL_HINT + 400_000),
        (vec![value("b"), value("d")], 2, TAIL_HINT + 400_000),
        // Adjacent blocks: one coalesced request.
        (vec![value("a"), value("b")], 2, TAIL_HINT + 800_000),
        // 400 KB apart, under the 1 MiB coalesce gap: still one request, which also
        // receives the gap.
        (vec![value("a"), value("c")], 2, TAIL_HINT + 1_200_000),
    ];
    for (wanted, requests, approx_bytes) in cases {
        let (counter, store) = stored(&bytes, Mode::Pass).await;
        let read = read_segment_blocks(&store, seg(), SIG, &set(&wanted))
            .await
            .unwrap();
        let mut want = wanted.clone();
        want.retain(|p| p != &value("zzz"));
        assert_eq!(partitions_of(&read), want);
        assert_eq!(read.requests, requests, "{wanted:?}");
        assert_eq!(counter.gets(), requests, "{wanted:?}");
        let diff = read.bytes_read.abs_diff(approx_bytes);
        assert!(diff < 2_000, "{wanted:?}: read {}", read.bytes_read);
        for block in &read.blocks {
            assert_eq!(
                block.entries[0].hashes.len() as u64,
                block.entries[0].num_rows - 1
            );
        }
    }
}

#[tokio::test]
async fn blocks_far_apart_cost_one_request_each() {
    // Wanted "a" and "c" have the 1.6 MB "b" between them, over the 1 MiB coalesce gap, so
    // they are two requests.
    let bytes = segment(&[
        (value("a"), 10),
        (value("b"), 200_000),
        (value("c"), 10),
        (value("d"), 200_000),
        (value("e"), 10),
    ]);
    let (counter, store) = stored(&bytes, Mode::Pass).await;
    let wanted = set(&[value("a"), value("c"), value("e")]);
    let read = read_segment_blocks(&store, seg(), SIG, &wanted)
        .await
        .unwrap();
    assert_eq!(
        partitions_of(&read),
        vec![value("a"), value("c"), value("e")]
    );
    // Tail (holds "e" and the footer), then "a" and "c" as two ranges.
    assert_eq!(read.requests, 3);
    assert_eq!(counter.gets(), 3);
    assert!(read.bytes_read < TAIL_HINT + 2_000);
}

#[tokio::test]
async fn missing_segment_is_its_own_kind() {
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let err = read_segment_blocks(&store, seg(), SIG, &set(&[Partition::Null]))
        .await
        .unwrap_err();
    assert_eq!(err.kind, "missing", "{err}");
}

#[tokio::test]
async fn store_errors_are_io() {
    let (_, store) = stored(&small(), Mode::Fail).await;
    let err = read_segment_blocks(&store, seg(), SIG, &set(&[Partition::Null]))
        .await
        .unwrap_err();
    assert_eq!(err.kind, "io", "{err}");
}

#[tokio::test]
async fn short_reads_fail_cleanly() {
    let small = small();
    let large = segment(&[(value("a"), 20_000), (value("b"), 20_000)]);
    let all = set(&[
        Partition::Unpartitioned,
        Partition::Null,
        value("a"),
        value("b"),
    ]);
    for (bytes, hint) in [(&small, TAIL_HINT), (&small, 16), (&large, 1024)] {
        for from_request in 0..4 {
            for drop in [1, 7, 8, 16, 100, usize::MAX] {
                let mode = Mode::Truncate { from_request, drop };
                let (counter, store) = stored(bytes, mode).await;
                let result =
                    read_segment_blocks_with_hint(&store, seg(), SIG, Some(&all), hint).await;
                if counter.gets() <= from_request {
                    assert!(result.is_ok(), "{mode:?} hint {hint}");
                    continue;
                }
                let err = result.unwrap_err();
                assert_eq!(err.kind, "truncated", "{mode:?} hint {hint}: {err}");
            }
        }
    }
}

#[tokio::test]
async fn wrong_signature_or_segment_is_refused() {
    let bytes = small();
    let (_, store) = stored(&bytes, Mode::Pass).await;
    let err = read_whole_segment(&store, seg(), SIG ^ 1)
        .await
        .unwrap_err();
    assert_eq!(err.kind, "signature");

    let other = SegmentId::from_u128(seg().as_u128() + 1).unwrap();
    let (_, store) = stored_at(other, &bytes, Mode::Pass).await;
    let err = read_whole_segment(&store, other, SIG).await.unwrap_err();
    assert_eq!(err.kind, "segment");
}

#[tokio::test]
async fn damaged_objects_fail_with_a_reason() {
    let bytes = small();
    let mut cases: Vec<(String, Bytes)> = vec![
        ("empty".into(), Bytes::new()),
        ("garbage".into(), Bytes::from(vec![0xAB; 1000])),
        ("trailer only".into(), bytes.slice(bytes.len() - 16..)),
    ];
    for n in (0..bytes.len()).step_by(3) {
        cases.push((format!("prefix {n}"), bytes.slice(..n)));
        cases.push((format!("suffix {n}"), bytes.slice(bytes.len() - n..)));
    }
    for pos in (0..bytes.len()).step_by(5) {
        let mut copy = bytes.to_vec();
        copy[pos] ^= 0x10;
        cases.push((format!("flip {pos}"), Bytes::from(copy)));
    }
    for (name, object) in cases {
        for hint in [16, 64, TAIL_HINT] {
            let (_, store) = stored(&object, Mode::Pass).await;
            let err = read_whole_segment_with_hint(&store, hint)
                .await
                .unwrap_err();
            assert!(!err.kind.is_empty(), "{name}");
            assert_ne!(err.kind, "io", "{name}: {err}");
            assert_ne!(err.kind, "missing", "{name}: {err}");
        }
    }
}

async fn read_whole_segment_with_hint(
    store: &Arc<dyn ObjectStore>,
    hint: u64,
) -> Result<SegmentRead, ReadError> {
    read_segment_blocks_with_hint(store, seg(), SIG, None, hint).await
}

#[test]
fn merged_ranges_match_object_store_coalescing() {
    let gap = OBJECT_STORE_COALESCE_DEFAULT;
    let cases: Vec<(Vec<Range<u64>>, usize)> = vec![
        (vec![], 0),
        (std::iter::once(0..10).collect(), 1),
        (vec![0..10, 10..20], 1),
        (vec![0..10, 10 + gap..20 + gap], 1),
        (vec![0..10, 11 + gap..20 + gap], 2),
        (vec![0..10, 11 + gap..20 + gap, 21 + gap..30 + gap], 2),
        (
            vec![0..10, 11 + gap..20 + gap, 21 + 2 * gap..30 + 2 * gap],
            3,
        ),
    ];
    for (ranges, want) in cases {
        assert_eq!(merge_ranges(&ranges).len(), want, "{ranges:?}");
    }
}

/// A store whose ranged reads come back short. `object_store`'s `get_ranges` coalescing
/// panics on such a read of merged ranges; the reader must report "truncated" instead.
#[tokio::test]
async fn a_short_merged_block_read_is_truncated_not_a_panic() {
    // "a" and "b" are adjacent and outside the tail, so they are one merged ranged read.
    let bytes = segment(&[(value("a"), 20_000), (value("b"), 20_000), (value("c"), 10)]);
    for drop in [1, 8, 1000, usize::MAX] {
        let mode = Mode::Truncate {
            from_request: 1,
            drop,
        };
        let (counter, store) = stored(&bytes, mode).await;
        let err = read_segment_blocks(&store, seg(), SIG, &set(&[value("a"), value("b")]))
            .await
            .unwrap_err();
        assert_eq!(err.kind, "truncated", "drop {drop}: {err}");
        assert_eq!(counter.gets(), 2, "drop {drop}");
    }
    // The same store without truncation reads both blocks with the same two requests.
    let (counter, store) = stored(&bytes, Mode::Pass).await;
    let read = read_segment_blocks(&store, seg(), SIG, &set(&[value("a"), value("b")]))
        .await
        .unwrap();
    assert_eq!(partitions_of(&read), vec![value("a"), value("b")]);
    assert_eq!((read.requests, counter.gets()), (2, 2));
}

#[tokio::test]
async fn the_two_step_read_reports_the_bytes_it_will_hold() {
    let bytes = segment(&[(value("a"), 20_000), (value("b"), 20_000), (value("c"), 10)]);
    let (_, store) = stored(&bytes, Mode::Pass).await;
    let tail = read_segment_tail(&store, seg(), SIG).await.unwrap();
    let a = tail
        .footer
        .blocks
        .iter()
        .find(|r| r.partition == value("a"))
        .unwrap()
        .len;
    let wanted = set(&[value("a")]);
    // The tail, the fetched bytes of blocks outside it, and every wanted block decoded.
    assert_eq!(tail.wanted_bytes(Some(&wanted)), TAIL_HINT + 2 * a);
    assert_eq!(tail.wanted_bytes(Some(&set(&[]))), TAIL_HINT);
    let remote: u64 = tail
        .footer
        .blocks
        .iter()
        .filter(|r| r.offset < tail.tail_start)
        .map(|r| r.len)
        .sum();
    assert_eq!(
        tail.wanted_bytes(None),
        TAIL_HINT + remote + tail.footer.blocks.iter().map(|r| r.len).sum::<u64>()
    );
    let read = tail.read_blocks(&store, Some(&wanted)).await.unwrap();
    assert_eq!(partitions_of(&read), vec![value("a")]);
    assert_eq!(read.requests, 2);
}

#[tokio::test]
async fn the_reservation_covers_the_gaps_a_merged_read_fetches() {
    // "a" and "c" are wanted; the large "b" lies between them and is fetched with them.
    let bytes = segment(&[
        (value("a"), 10),
        (value("b"), 20_000),
        (value("c"), 10),
        (value("d"), 20_000),
    ]);
    let (_, store) = stored(&bytes, Mode::Pass).await;
    let wanted = set(&[value("a"), value("c")]);
    let tail = read_segment_tail_with_hint(&store, seg(), SIG, 1024)
        .await
        .unwrap();
    let need = tail.wanted_bytes(Some(&wanted));
    let read = tail.read_blocks(&store, Some(&wanted)).await.unwrap();
    assert_eq!(partitions_of(&read), vec![value("a"), value("c")]);
    assert!(read.bytes_read > 20_000 * 8, "the gap was fetched");
    assert!(need >= read.bytes_read, "{need} < {}", read.bytes_read);
}
