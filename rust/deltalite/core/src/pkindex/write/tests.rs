use std::collections::HashMap;
use std::sync::Arc;

use arrow_array::{Int64Array, RecordBatch, StringArray};
use arrow_schema::{Field, Schema};

use super::*;
use crate::pkindex::naming::parse_file_uuid;

fn values(pairs: &[(&str, Option<&str>)]) -> HashMap<String, Option<String>> {
    pairs
        .iter()
        .map(|(k, v)| (k.to_string(), v.map(str::to_string)))
        .collect()
}

#[test]
fn partition_of_reads_the_raw_value() {
    type Case = (
        HashMap<String, Option<String>>,
        Option<&'static str>,
        Partition,
    );
    let cases: Vec<Case> = vec![
        (values(&[]), None, Partition::Unpartitioned),
        (values(&[("p", Some("x"))]), None, Partition::Unpartitioned),
        (
            values(&[("p", Some("x"))]),
            Some("p"),
            Partition::Value("x".into()),
        ),
        (
            values(&[("p", Some("a/b %"))]),
            Some("p"),
            Partition::Value("a/b %".into()),
        ),
        (values(&[("p", None)]), Some("p"), Partition::Null),
        (values(&[("p", Some(""))]), Some("p"), Partition::Null),
        (values(&[]), Some("p"), Partition::Null),
        (values(&[("q", Some("x"))]), Some("p"), Partition::Null),
    ];
    for (vals, col, want) in cases {
        assert_eq!(partition_of(&vals, col), want, "{vals:?} {col:?}");
    }
}

#[test]
fn file_ids_name_the_segment_with_ascending_ordinals() {
    let segment = SegmentId::from_u128(0x1_2345_6789_abcd_ef01_2345).unwrap();
    let ids = FileIds::new(segment);
    for want in 0..5u32 {
        let id = ids.next_uuid();
        assert_eq!(parse_file_uuid(&id), Some((segment, want)));
    }
    ids.next
        .store(crate::pkindex::naming::MAX_ORDINAL, Ordering::Relaxed);
    let past = ids.next_uuid();
    assert_eq!(past.get_version_num(), 4);
    assert_eq!(parse_file_uuid(&past), None);
}

#[test]
fn index_collectors_give_up_when_the_pool_is_full() {
    let pool = IndexPool::new(64 * 1024);
    let mut a = pool.collector();
    assert!(a.reserve(4096).is_some());
    let mut b = pool.collector();
    assert!(
        b.reserve(8192).is_none(),
        "the pool holds 8192 hashes in all"
    );
    assert!(b.finish().is_none());
    let kept = a.finish().unwrap();
    assert!(pool.reserved() > 0);
    let (_, share) = kept.into_parts();
    assert!(pool.reserved() > 0, "the share keeps the bytes reserved");
    drop(share);
    assert_eq!(pool.reserved(), 0);
}

fn index(mode: PkIndexMode) -> Arc<UpsertIndex> {
    UpsertIndex::new(mode, &["id".to_string()], &[DataType::Utf8], Some("p")).unwrap()
}

#[test]
fn upsert_index_needs_a_mode_that_writes_and_stable_hashes() {
    let pks = ["id".to_string()];
    assert!(UpsertIndex::new(PkIndexMode::Off, &pks, &[DataType::Int64], None).is_none());
    assert!(UpsertIndex::new(PkIndexMode::On, &pks, &[DataType::Float64], None).is_none());
    for mode in [PkIndexMode::Write, PkIndexMode::Shadow, PkIndexMode::On] {
        let ix = UpsertIndex::new(mode, &pks, &[DataType::Int64], None).unwrap();
        assert_eq!(ix.reads(), mode.reads());
        assert_eq!(ix.shadow(), mode == PkIndexMode::Shadow);
    }
}

#[test]
fn should_learn_only_files_without_a_valid_entry() {
    let ix = index(PkIndexMode::On);
    let named = format!(
        "p=a/part-00000-{}-c000.zstd.parquet",
        ix.file_ids.next_uuid()
    );
    let unnamed = format!("p=a/part-00000-{}-c000.zstd.parquet", Uuid::new_v4());
    let cases = [
        (&named, IndexDecision::Unknown("missing"), true),
        (&unnamed, IndexDecision::Unknown("unnamed"), true),
        (&named, IndexDecision::Undecided, false),
        (&unnamed, IndexDecision::Undecided, true),
        (&unnamed, IndexDecision::Cache { hit: false }, false),
        (&named, IndexDecision::Index { hit: false }, false),
    ];
    for (path, decision, want) in cases {
        assert_eq!(ix.should_learn(path, decision), want, "{path} {decision:?}");
    }
}

#[test]
fn shadow_check_counts_both_kinds_of_disagreement() {
    let mut out = PartitionIndexOutcome::default();
    let cases = [
        (IndexDecision::Index { hit: false }, true),
        (IndexDecision::Index { hit: false }, false),
        (IndexDecision::Index { hit: true }, false),
        (IndexDecision::Index { hit: true }, true),
        (IndexDecision::Unknown("x"), true),
        (IndexDecision::Undecided, true),
        (IndexDecision::Cache { hit: false }, true),
    ];
    for (decision, probe_hit) in cases {
        out.shadow_check(decision, probe_hit, "f");
    }
    assert_eq!(out.shadow_false_negatives, 1);
    assert_eq!(out.shadow_false_positives, 1);
}

fn collected(pool: &Arc<IndexPool>, hashes: &[u64]) -> KeyCollector {
    let mut c = pool.collector();
    c.reserve(hashes.len()).unwrap().extend_from_slice(hashes);
    c
}

#[test]
fn learned_entries_need_matching_row_counts_and_a_full_collector() {
    let pool = IndexPool::new(1 << 20);
    let mut fallbacks = Fallbacks::default();
    let p = Partition::Value("a".into());
    let e = learned_entry(
        "f",
        10,
        Some(3),
        p.clone(),
        3,
        collected(&pool, &[1, 2]),
        &mut fallbacks,
    )
    .unwrap();
    assert_eq!(e.entry.kind, EntryKind::Learned);
    assert_eq!((e.entry.num_rows, e.entry.file_size), (3, 10));
    assert_eq!(e.entry.hashes, vec![1, 2]);
    assert_eq!(e.partition, p);

    let none = [
        (None, 3, "no_num_records"),
        (Some(3), 4, "row_count"),
        (Some(4), 3, "row_count"),
    ];
    for (num_records, footer_rows, reason) in none {
        let mut fallbacks = Fallbacks::default();
        let e = learned_entry(
            "f",
            10,
            num_records,
            p.clone(),
            footer_rows,
            collected(&pool, &[1]),
            &mut fallbacks,
        );
        assert!(e.is_none());
        assert_eq!(fallbacks.0.get(reason), Some(&1), "{reason}");
    }

    let tiny = IndexPool::new(8);
    let mut c = tiny.collector();
    assert!(c.reserve(2).is_none());
    let mut fallbacks = Fallbacks::default();
    assert!(learned_entry("f", 10, Some(3), p, 3, c, &mut fallbacks).is_none());
    assert_eq!(fallbacks.0.get("budget"), Some(&1));
}

fn table_schema() -> SchemaRef {
    Arc::new(Schema::new(vec![
        Field::new("id", DataType::Utf8, true),
        Field::new("v", DataType::Int64, true),
        Field::new("p", DataType::Utf8, true),
    ]))
}

fn batch(ids: &[Option<&str>]) -> RecordBatch {
    let n = ids.len();
    RecordBatch::try_new(
        table_schema(),
        vec![
            Arc::new(StringArray::from(ids.to_vec())),
            Arc::new(Int64Array::from(vec![1; n])),
            Arc::new(StringArray::from(vec!["a"; n])),
        ],
    )
    .unwrap()
}

fn add(path: &str, num_records: Option<u64>) -> Add {
    Add {
        path: path.to_string(),
        size: 123,
        partition_values: values(&[("p", Some("a"))]),
        stats: num_records.map(|n| format!("{{\"numRecords\":{n}}}")),
        ..Default::default()
    }
}

#[test]
fn written_entries_need_the_add_row_count() {
    let schema = table_schema();
    let pks = vec!["id".to_string()];
    let pkset = PkSet::new(&schema, &pks).unwrap();
    // (rows written per file, Add numRecords, entry expected, fallback reason)
    type Case = (
        Vec<Option<&'static str>>,
        Option<u64>,
        bool,
        Option<&'static str>,
    );
    let cases: Vec<Case> = vec![
        (vec![Some("a"), Some("b"), None], Some(3), true, None),
        (
            vec![Some("a"), Some("b")],
            Some(3),
            false,
            Some("row_count"),
        ),
        (vec![Some("a")], None, false, Some("no_num_records")),
        (vec![None, None], Some(2), true, None),
    ];
    for (ids, num_records, want_entry, reason) in cases {
        let mut keys = OutputKeys::for_index(IndexPool::new(1 << 20), &schema, &pks).unwrap();
        keys.note_write(&pkset, &batch(&ids)).unwrap();
        keys.note_flush(&[add("p=a/part-1.parquet", num_records)]);
        let (entries, fallbacks) = keys.into_entries(Some("p"));
        assert_eq!(entries.len(), usize::from(want_entry), "{ids:?}");
        if let Some(e) = entries.first() {
            let mut want = Vec::new();
            pkset
                .hash_columns(&[batch(&ids).column(0).clone()], ids.len(), &mut want)
                .unwrap();
            let mut got = e.entry.hashes.clone();
            got.sort_unstable();
            want.sort_unstable();
            assert_eq!(got, want);
            assert_eq!(e.entry.kind, EntryKind::Written);
            assert_eq!(e.entry.path, "p=a/part-1.parquet");
            assert_eq!(e.entry.file_size, 123);
            assert_eq!(e.partition, Partition::Value("a".into()));
        }
        assert_eq!(fallbacks.0.keys().next().copied(), reason, "{ids:?}");
    }
}

#[test]
fn a_flush_resets_the_row_count_per_file() {
    let schema = table_schema();
    let pks = vec!["id".to_string()];
    let pkset = PkSet::new(&schema, &pks).unwrap();
    let mut keys = OutputKeys::for_index(IndexPool::new(1 << 20), &schema, &pks).unwrap();
    keys.note_write(&pkset, &batch(&[Some("a"), Some("b")]))
        .unwrap();
    keys.note_flush(&[add("p=a/f1.parquet", Some(2))]);
    keys.note_flush(&[]);
    keys.note_write(&pkset, &batch(&[Some("c")])).unwrap();
    keys.note_flush(&[add("p=a/f2.parquet", Some(1))]);
    let (entries, fallbacks) = keys.into_entries(Some("p"));
    assert!(fallbacks.0.is_empty(), "{fallbacks:?}");
    let rows: Vec<(String, u64, usize)> = entries
        .iter()
        .map(|e| (e.entry.path.clone(), e.entry.num_rows, e.entry.hashes.len()))
        .collect();
    assert_eq!(
        rows,
        vec![
            ("p=a/f1.parquet".into(), 2, 2),
            ("p=a/f2.parquet".into(), 1, 1)
        ]
    );
}

#[test]
fn a_full_pool_leaves_the_written_file_without_an_entry() {
    let schema = table_schema();
    let pks = vec!["id".to_string()];
    let pkset = PkSet::new(&schema, &pks).unwrap();
    let mut keys = OutputKeys::for_index(IndexPool::new(8), &schema, &pks).unwrap();
    keys.note_write(&pkset, &batch(&[Some("a"), Some("b")]))
        .unwrap();
    keys.note_flush(&[add("p=a/f1.parquet", Some(2))]);
    let (entries, fallbacks) = keys.into_entries(Some("p"));
    assert!(entries.is_empty());
    assert_eq!(fallbacks.0.get("budget"), Some(&1));
}

#[tokio::test]
async fn a_segment_with_entries_is_written_and_decodes() {
    let ix = index(PkIndexMode::Write);
    let pool = IndexPool::new(1 << 20);
    let store: Arc<dyn ObjectStore> = Arc::new(object_store::memory::InMemory::new());

    let mut empty = SegmentAssembly::new(&ix);
    let stats = empty.put(&store).await;
    assert_eq!((stats.bytes, stats.failed), (0, false));

    let mut segment = SegmentAssembly::new(&ix);
    let mut fallbacks = Fallbacks::default();
    let learned = learned_entry(
        "p=a/old.parquet",
        7,
        Some(2),
        Partition::Value("a".into()),
        2,
        collected(&pool, &[5, 9]),
        &mut fallbacks,
    )
    .unwrap();
    segment.add(learned, &mut fallbacks);
    let stats = segment.put(&store).await;
    assert!(!stats.failed);
    assert_eq!(stats.learned_entries, 1);
    assert!(stats.bytes > 0);

    let read =
        crate::pkindex::read::read_whole_segment(&store, ix.file_ids.segment(), ix.signature)
            .await
            .unwrap();
    assert_eq!(read.blocks.len(), 1);
    assert_eq!(read.blocks[0].entries[0].hashes, vec![5, 9]);

    let cache = ProbeCache::new(1 << 20);
    segment.store_in_cache(&cache, "t", ix.signature, false);
    assert_eq!(
        cache
            .get(&file_key("t", "p=a/old.parquet"), ix.signature)
            .as_deref(),
        Some(&[5u64, 9][..])
    );
    assert!(pool.reserved() == 0, "entries released their pool share");
}

#[test]
fn a_failed_reservation_releases_nothing() {
    let pool = IndexPool::new(100);
    let held = crate::probecache::PoolShare::reserve(pool.clone(), 80).unwrap();
    // A refused share must not give back bytes it never took.
    assert!(crate::probecache::PoolShare::reserve(pool.clone(), 40).is_none());
    assert_eq!(pool.reserved(), 80);
    drop(held);
    assert_eq!(pool.reserved(), 0);
}
