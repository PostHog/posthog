use std::sync::Arc;

use object_store::memory::InMemory;
use object_store::{ObjectStoreExt, PutPayload};
use uuid::Uuid;

use super::*;
use crate::limits::ProcessLimits;
use crate::pkindex::format::{EntryKind, SegmentBuilder};
use crate::pkindex::naming::segment_path;
use crate::pkindex::PkIndexMode;

fn index(mode: PkIndexMode) -> Arc<UpsertIndex> {
    UpsertIndex::new(
        mode,
        &["id".to_string()],
        &[arrow_schema::DataType::Int64],
        Some("p"),
    )
    .unwrap()
}

fn budgets() -> Budgets {
    Budgets::new(
        1 << 20,
        1 << 20,
        Arc::new(ProcessLimits::with_fetch(4, 4, 1 << 20, 1 << 20)),
    )
}

fn value(v: &str) -> Partition {
    Partition::Value(v.to_string())
}

fn named(ix: &UpsertIndex, name: &str) -> String {
    format!(
        "p={name}/part-00000-{}-c000.zstd.parquet",
        ix.file_ids.next_uuid()
    )
}

fn unnamed(name: &str) -> String {
    format!("p={name}/part-00000-{}-c000.zstd.parquet", Uuid::new_v4())
}

fn entry(kind: EntryKind, path: &str, size: u64, rows: u64, hashes: &[u64]) -> Entry {
    Entry {
        kind,
        path: path.to_string(),
        file_size: size,
        num_rows: rows,
        hashes: hashes.to_vec(),
    }
}

async fn put_segment(
    store: &Arc<dyn ObjectStore>,
    segment: SegmentId,
    signature: u64,
    entries: Vec<(Partition, Entry)>,
) {
    let mut b = SegmentBuilder::new(segment, signature);
    for (p, e) in entries {
        assert!(b.add(p, e));
    }
    store
        .put(&segment_path(segment), PutPayload::from_bytes(b.finish(1)))
        .await
        .unwrap();
}

fn candidate<'a>(path: &'a str, size: u64, num_records: Option<u64>, p: &str) -> CandidateFile<'a> {
    CandidateFile {
        path,
        size,
        num_records,
        partition: value(p),
    }
}

#[tokio::test]
async fn entries_decide_only_exactly_matching_live_files() {
    let ix = index(PkIndexMode::On);
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let seg = ix.file_ids.segment();
    let files: Vec<String> = (0..7).map(|_| named(&ix, "a")).collect();
    let w = EntryKind::Written;
    put_segment(
        &store,
        seg,
        ix.signature,
        vec![
            (value("a"), entry(w, &files[0], 100, 3, &[1, 2, 3])),
            (value("a"), entry(w, &files[1], 100, 3, &[10, 20])),
            (value("a"), entry(w, &files[2], 100, 3, &[10])),
            (value("a"), entry(w, &files[3], 100, 3, &[10])),
            (value("a"), entry(w, &files[4], 100, 3, &[10])),
            // files[5] has no entry; files[6]'s entry sits in another partition's block.
            (value("b"), entry(w, &files[6], 100, 3, &[10])),
        ],
    )
    .await;
    let plans = vec![PartitionPlan {
        source_hashes: vec![2, 5].into(),
        candidates: vec![
            candidate(&files[0], 100, Some(3), "a"),
            candidate(&files[1], 100, Some(3), "a"),
            candidate(&files[2], 99, Some(3), "a"),
            candidate(&files[3], 100, Some(4), "a"),
            candidate(&files[4], 100, None, "a"),
            candidate(&files[5], 100, Some(3), "a"),
            candidate(&files[6], 100, Some(3), "a"),
        ],
        live_segments: vec![(seg, 1)],
    }];
    let (decisions, stats, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
    assert_eq!(
        decisions[0],
        vec![
            IndexDecision::Index { hit: true },
            IndexDecision::Index { hit: false },
            IndexDecision::Unknown("size"),
            IndexDecision::Unknown("row_count"),
            IndexDecision::Unknown("no_num_records"),
            IndexDecision::Unknown("no_entry"),
            IndexDecision::Unknown("no_entry"),
        ]
    );
    assert_eq!(
        (stats.index_hits, stats.index_misses, stats.unknown),
        (1, 1, 5)
    );
    assert_eq!(stats.segments_read, 1);
    assert_eq!(stats.requests, 1);
    assert!(stats.bytes_read > 0);
    assert_eq!(stats.fallbacks.0.get("no_entry"), Some(&2));
}

#[tokio::test]
async fn read_errors_leave_the_segments_files_to_the_probe() {
    let ix = index(PkIndexMode::On);
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let missing = named(&ix, "a");
    let other = UpsertIndex::new(
        PkIndexMode::On,
        &["other".to_string()],
        &[arrow_schema::DataType::Int64],
        Some("p"),
    )
    .unwrap();
    let foreign = named(&other, "a");
    put_segment(
        &store,
        other.file_ids.segment(),
        other.signature,
        vec![(value("a"), entry(EntryKind::Written, &foreign, 1, 1, &[1]))],
    )
    .await;
    let legacy = unnamed("a");
    let plans = vec![PartitionPlan {
        source_hashes: vec![1].into(),
        candidates: vec![
            candidate(&missing, 1, Some(1), "a"),
            candidate(&foreign, 1, Some(1), "a"),
            candidate(&legacy, 1, Some(1), "a"),
        ],
        live_segments: vec![],
    }];
    let (decisions, _, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
    assert_eq!(
        decisions[0],
        vec![
            IndexDecision::Unknown("missing"),
            IndexDecision::Unknown("signature"),
            IndexDecision::Unknown("unnamed"),
        ]
    );
}

#[tokio::test]
async fn a_learned_entry_in_another_files_segment_decides_an_unnamed_file() {
    let ix = index(PkIndexMode::On);
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let legacy = unnamed("a");
    let newer = named(&ix, "a");
    put_segment(
        &store,
        ix.file_ids.segment(),
        ix.signature,
        vec![
            (
                value("a"),
                entry(EntryKind::Learned, &legacy, 50, 2, &[7, 8]),
            ),
            (value("a"), entry(EntryKind::Written, &newer, 60, 1, &[9])),
        ],
    )
    .await;
    // `newer` was pruned by stats: not a candidate, but its segment is live.
    let plans = vec![PartitionPlan {
        source_hashes: vec![1].into(),
        candidates: vec![candidate(&legacy, 50, Some(2), "a")],
        live_segments: vec![(ix.file_ids.segment(), 1)],
    }];
    let (decisions, _, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
    assert_eq!(decisions[0], vec![IndexDecision::Index { hit: false }]);

    // Without the live segment the file is unknown.
    let plans = vec![PartitionPlan {
        live_segments: vec![],
        ..plans.into_iter().next().unwrap()
    }];
    let (decisions, _, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
    assert_eq!(decisions[0], vec![IndexDecision::Unknown("unnamed")]);
}

#[tokio::test]
async fn the_cache_decides_first_and_on_mode_warms_it_with_misses() {
    for mode in [PkIndexMode::On, PkIndexMode::Shadow] {
        let ix = index(mode);
        let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
        let cached = named(&ix, "a");
        let miss = named(&ix, "a");
        let hit = named(&ix, "a");
        put_segment(
            &store,
            ix.file_ids.segment(),
            ix.signature,
            vec![
                (value("a"), entry(EntryKind::Written, &miss, 1, 1, &[3])),
                (value("a"), entry(EntryKind::Written, &hit, 1, 1, &[4])),
            ],
        )
        .await;
        let cache = ProbeCache::new(1 << 20);
        cache.insert(file_key("t", &cached), ix.signature, vec![4]);
        let plans = vec![
            PartitionPlan {
                source_hashes: vec![4].into(),
                candidates: vec![
                    candidate(&cached, 1, Some(1), "a"),
                    candidate(&miss, 1, Some(1), "a"),
                    candidate(&hit, 1, Some(1), "a"),
                ],
                live_segments: vec![],
            },
            // No matchable source key: planning leaves the partition to the worker.
            PartitionPlan {
                source_hashes: vec![].into(),
                candidates: vec![candidate(&cached, 1, Some(1), "a")],
                live_segments: vec![],
            },
        ];
        let lookup = CacheLookup {
            cache: &cache,
            table_url: "t",
            signature: ix.signature,
        };
        let (decisions, stats, _) = resolve(&store, &ix, &plans, Some(lookup), &budgets(), 4).await;
        assert_eq!(
            decisions,
            vec![
                vec![
                    IndexDecision::Cache { hit: true },
                    IndexDecision::Index { hit: false },
                    IndexDecision::Index { hit: true },
                ],
                vec![IndexDecision::Undecided],
            ],
            "{mode}"
        );
        assert_eq!(stats.cache_hits, 1);
        // Warmed under the index-derived signature only, so `Shadow` and `Off` never see it.
        let derived = index_derived_signature(ix.signature);
        let warmed = cache.get(&file_key("t", &miss), derived).is_some();
        assert_eq!(warmed, mode == PkIndexMode::On, "{mode}");
        assert!(cache.get(&file_key("t", &miss), ix.signature).is_none());
        assert!(cache.get(&file_key("t", &hit), derived).is_none());
    }
}

#[tokio::test]
async fn many_segments_are_read_concurrently_and_all_decide() {
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let reader = index(PkIndexMode::On);
    let mut paths = Vec::new();
    for _ in 0..20 {
        let writer = index(PkIndexMode::On);
        let path = named(&writer, "a");
        put_segment(
            &store,
            writer.file_ids.segment(),
            writer.signature,
            vec![(value("a"), entry(EntryKind::Written, &path, 1, 1, &[1]))],
        )
        .await;
        paths.push(path);
    }
    let plans = vec![PartitionPlan {
        source_hashes: vec![2].into(),
        candidates: paths
            .iter()
            .map(|p| candidate(p, 1, Some(1), "a"))
            .collect(),
        live_segments: vec![],
    }];
    for concurrency in [1, 3, 64] {
        let (decisions, stats, _) =
            resolve(&store, &reader, &plans, None, &budgets(), concurrency).await;
        assert!(decisions[0]
            .iter()
            .all(|d| *d == IndexDecision::Index { hit: false }));
        assert_eq!(stats.segments_read, 20);
    }
}

/// What the second phase of a read sees, for
/// `a_named_file_missing_from_its_segment_is_found_in_another_live_segment`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OwnSegment {
    /// The file's own segment holds entries, but none for the file.
    NoEntry,
    /// The file's own segment is not there.
    Missing,
    /// The file's own segment holds an entry for it that a guard refuses.
    Refused,
}

#[tokio::test]
async fn a_named_file_missing_from_its_segment_is_found_in_another_live_segment() {
    // `f` and `g` name segment `own`; `learner` holds a learned entry for `f` and the
    // entry of `h`, a live file of the partition that stats pruned. `other` is a live
    // segment of partition "b" only.
    let cases = [
        (
            OwnSegment::NoEntry,
            false,
            IndexDecision::Index { hit: false },
            2,
        ),
        (
            OwnSegment::Missing,
            false,
            IndexDecision::Index { hit: false },
            2,
        ),
        (
            OwnSegment::Refused,
            false,
            IndexDecision::Unknown("size"),
            1,
        ),
        // `h` is a candidate too: the first phase reads `learner` for "a" and finds `f`'s
        // entry there, so the second phase reads nothing.
        (
            OwnSegment::NoEntry,
            true,
            IndexDecision::Index { hit: false },
            2,
        ),
    ];
    for (own_state, h_candidate, want, segments_read) in cases {
        let ctx = format!("{own_state:?} h_candidate={h_candidate}");
        let ix = index(PkIndexMode::On);
        let learner = index(PkIndexMode::On);
        let other = index(PkIndexMode::On);
        let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
        let (f, g) = (named(&ix, "a"), named(&ix, "a"));
        let h = named(&learner, "a");
        let b = named(&other, "b");
        let w = EntryKind::Written;
        let mut own = vec![(value("a"), entry(w, &g, 10, 1, &[20]))];
        match own_state {
            OwnSegment::NoEntry => {}
            OwnSegment::Missing => own.clear(),
            OwnSegment::Refused => own.push((value("a"), entry(w, &f, 11, 2, &[7, 8]))),
        }
        if !own.is_empty() {
            put_segment(&store, ix.file_ids.segment(), ix.signature, own).await;
        }
        put_segment(
            &store,
            learner.file_ids.segment(),
            ix.signature,
            vec![
                (value("a"), entry(EntryKind::Learned, &f, 10, 2, &[7, 8])),
                (value("a"), entry(w, &h, 10, 1, &[30])),
            ],
        )
        .await;
        put_segment(
            &store,
            other.file_ids.segment(),
            ix.signature,
            vec![(value("b"), entry(w, &b, 10, 1, &[40]))],
        )
        .await;
        let mut candidates = vec![
            candidate(&f, 10, Some(2), "a"),
            candidate(&g, 10, Some(1), "a"),
        ];
        if h_candidate {
            candidates.push(candidate(&h, 10, Some(1), "a"));
        }
        let plans = vec![
            PartitionPlan {
                source_hashes: vec![1].into(),
                candidates,
                live_segments: vec![(ix.file_ids.segment(), 2), (learner.file_ids.segment(), 1)],
            },
            // Partition "b" is decided by its own segment and never needs a second read.
            PartitionPlan {
                source_hashes: vec![1].into(),
                candidates: vec![candidate(&b, 10, Some(1), "b")],
                live_segments: vec![(other.file_ids.segment(), 1)],
            },
        ];
        let (decisions, stats, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
        assert_eq!(decisions[0][0], want, "{ctx}");
        let g_decision = match own_state {
            OwnSegment::Missing => IndexDecision::Unknown("missing"),
            _ => IndexDecision::Index { hit: false },
        };
        assert_eq!(decisions[0][1], g_decision, "{ctx}");
        assert_eq!(
            decisions[1],
            vec![IndexDecision::Index { hit: false }],
            "{ctx}"
        );
        // `own` and `other` in the first phase; `learner` once, in either phase.
        assert_eq!(stats.segments_read, segments_read + 1, "{ctx}: {stats:?}");
    }
}

#[tokio::test]
async fn a_read_over_the_fetch_cap_leaves_its_files_to_the_probe() {
    let ix = index(PkIndexMode::On);
    let store: Arc<dyn ObjectStore> = Arc::new(InMemory::new());
    let seg = ix.file_ids.segment();
    let big = named(&ix, "a");
    // 200,000 hashes: a 1.6 MB block, over the 1 MiB fetch cap of `budgets()`.
    let hashes: Vec<u64> = (0..200_000).collect();
    put_segment(
        &store,
        seg,
        ix.signature,
        vec![(
            value("a"),
            entry(EntryKind::Written, &big, 100, 200_000, &hashes),
        )],
    )
    .await;
    let plans = vec![PartitionPlan {
        source_hashes: vec![1_000_000].into(),
        candidates: vec![candidate(&big, 100, Some(200_000), "a")],
        live_segments: vec![(seg, 1)],
    }];
    let (decisions, stats, _) = resolve(&store, &ix, &plans, None, &budgets(), 4).await;
    assert_eq!(decisions[0], vec![IndexDecision::Unknown("too_large")]);
    assert_eq!(stats.fallbacks.0.get("too_large"), Some(&1));
}
