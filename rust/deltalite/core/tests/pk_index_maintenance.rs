//! The PK index in compaction and its garbage collection: compaction outputs carry
//! entries exactly like upsert outputs, a dropped bin takes its segment with it, the
//! probe cache follows each compaction commit, and GC deletes only old segments that no
//! live file names.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use arrow_array::{Array, ArrayRef, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema, SchemaRef};
use bytes::Bytes;
use deltalake::kernel::{DataType as KernelType, StructField};
use deltalake::operations::create::CreateBuilder;
use deltalake::writer::{DeltaWriter, RecordBatchWriter};
use deltalake::{DeltaTable, Path};
use deltalite_core::compact::{compact, CompactOptions, CompactStats};
use deltalite_core::handle::TableHandle;
use deltalite_core::limits::ProcessLimits;
use deltalite_core::pkhash::{persisted_signature, KeyHasher};
use deltalite_core::pkindex::format::{Partition, SegmentBuilder};
use deltalite_core::pkindex::gc::{pk_index_gc, GcStats};
use deltalite_core::pkindex::naming::{parse_data_file, segment_path, SegmentId};
use deltalite_core::pkindex::read::read_whole_segment;
use deltalite_core::pkindex::{PkIndexMode, FORMAT_DIR, INDEX_DIR};
use deltalite_core::table::{open_table, MultipartConfig};
use deltalite_core::upsert::{UpsertOptions, UpsertStats};
use deltalite_core::ProbeCache;
use object_store::{ObjectStoreExt, PutPayload};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;

// ---- fixtures ----------------------------------------------------------------------

fn schema(partitioned: bool) -> SchemaRef {
    let mut fields = vec![
        Field::new("pk", DataType::Utf8, true),
        Field::new("v", DataType::Int64, true),
    ];
    if partitioned {
        fields.push(Field::new("p", DataType::Utf8, true));
    }
    Arc::new(Schema::new(fields))
}

/// Rows `pk = <prefix><i>` with value `v`; every seventh key is NULL when `nulls`.
fn rows(
    s: &SchemaRef,
    prefix: &str,
    ids: std::ops::Range<usize>,
    v: i64,
    p: Option<&str>,
    nulls: bool,
) -> RecordBatch {
    let n = ids.len();
    let pks: Vec<Option<String>> = ids
        .map(|i| (!nulls || i % 7 != 3).then(|| format!("{prefix}{i:06}")))
        .collect();
    let mut cols: Vec<ArrayRef> = vec![
        Arc::new(StringArray::from(pks)),
        Arc::new(Int64Array::from(vec![v; n])),
    ];
    if s.fields().len() == 3 {
        cols.push(Arc::new(StringArray::from(vec![p; n])));
    }
    RecordBatch::try_new(s.clone(), cols).unwrap()
}

async fn create(dir: &std::path::Path, partitioned: bool) -> DeltaTable {
    let mut builder = CreateBuilder::new()
        .with_location(dir.to_str().unwrap())
        .with_columns(vec![
            StructField::new("pk", KernelType::STRING, true),
            StructField::new("v", KernelType::LONG, true),
        ]);
    if partitioned {
        builder = builder
            .with_columns(vec![StructField::new("p", KernelType::STRING, true)])
            .with_partition_columns(vec!["p".to_string()]);
    }
    builder.await.unwrap()
}

/// `files` small delta-rs appends per partition value (UUIDv4 names, no index).
async fn fragmented(dir: &std::path::Path, parts: &[Option<&str>], files: usize) -> DeltaTable {
    let partitioned = !parts.is_empty();
    let mut table = create(dir, partitioned).await;
    let s = schema(partitioned);
    let parts: Vec<Option<&str>> = if partitioned {
        parts.to_vec()
    } else {
        vec![None]
    };
    for f in 0..files {
        for (i, p) in parts.iter().enumerate() {
            let b = rows(
                &s,
                &format!("k{i}-"),
                f * 20..f * 20 + 20,
                f as i64,
                *p,
                true,
            );
            let mut w = RecordBatchWriter::for_table(&table).unwrap();
            w.write(b).await.unwrap();
            w.flush_and_commit(&mut table).await.unwrap();
        }
    }
    table
}

/// Rows for the given key ids.
fn keyed(s: &SchemaRef, prefix: &str, ids: &[usize], v: i64, p: Option<&str>) -> RecordBatch {
    let pks: Vec<String> = ids.iter().map(|i| format!("{prefix}{i:06}")).collect();
    let n = ids.len();
    let mut cols: Vec<ArrayRef> = vec![
        Arc::new(StringArray::from(pks)),
        Arc::new(Int64Array::from(vec![v; n])),
    ];
    if s.fields().len() == 3 {
        cols.push(Arc::new(StringArray::from(vec![p; n])));
    }
    RecordBatch::try_new(s.clone(), cols).unwrap()
}

async fn reopen(dir: &std::path::Path) -> DeltaTable {
    open_table(dir.to_str().unwrap(), HashMap::new())
        .await
        .unwrap()
}

async fn handle(dir: &std::path::Path) -> TableHandle {
    TableHandle::open(dir.to_str().unwrap().into(), HashMap::new())
        .await
        .unwrap()
}

fn limits() -> Arc<ProcessLimits> {
    Arc::new(ProcessLimits::with_fetch(8, 16, 256 << 20, 256 << 20))
}

fn compact_opts(keys: bool, mode: PkIndexMode, cache: Option<Arc<ProbeCache>>) -> CompactOptions {
    CompactOptions {
        target_file_size: Some(64 << 20),
        limits: limits(),
        primary_keys: if keys {
            vec!["pk".to_string()]
        } else {
            Vec::new()
        },
        pk_index: mode,
        probe_cache: cache,
        ..Default::default()
    }
}

async fn run(table: &DeltaTable, o: CompactOptions) -> (CompactStats, DeltaTable) {
    let (stats, state) = tokio::time::timeout(Duration::from_secs(120), compact(table, o))
        .await
        .expect("compaction hung")
        .expect("compaction failed");
    let mut after = table.clone();
    if let Some(state) = state {
        after.state = Some(state);
    }
    (stats, after)
}

fn upsert_opts(
    partitioned: bool,
    mode: PkIndexMode,
    cache: Option<Arc<ProbeCache>>,
) -> UpsertOptions {
    UpsertOptions {
        primary_keys: vec!["pk".to_string()],
        partition_key: partitioned.then(|| "p".to_string()),
        limits: limits(),
        probe_cache: cache,
        pk_index: mode,
        ..Default::default()
    }
}

async fn upsert(h: &mut TableHandle, batch: RecordBatch, opts: UpsertOptions) -> UpsertStats {
    let s = batch.schema();
    h.upsert(vec![batch], s, opts, MultipartConfig::default())
        .await
        .unwrap()
}

/// Every live (partition, pk, v) row, sorted.
async fn read_rows(table: &DeltaTable) -> Vec<(Option<String>, Option<String>, i64)> {
    let mut out = Vec::new();
    for view in table.snapshot().unwrap().log_data().iter() {
        let p = view
            .remove_action(false)
            .partition_values
            .and_then(|pv| pv.get("p").cloned().flatten());
        for batch in read_file(table, view.path().as_ref()).await {
            let pk = batch.column_by_name("pk").unwrap();
            let pk = pk.as_any().downcast_ref::<StringArray>().unwrap();
            let v = batch.column_by_name("v").unwrap();
            let v = v.as_any().downcast_ref::<Int64Array>().unwrap();
            for i in 0..batch.num_rows() {
                out.push((
                    p.clone(),
                    (!pk.is_null(i)).then(|| pk.value(i).to_string()),
                    v.value(i),
                ));
            }
        }
    }
    out.sort();
    out
}

async fn read_file(table: &DeltaTable, path: &str) -> Vec<RecordBatch> {
    let store = table.object_store();
    let bytes: Bytes = store
        .get(&Path::parse(path).unwrap())
        .await
        .unwrap()
        .bytes()
        .await
        .unwrap();
    ParquetRecordBatchReaderBuilder::try_new(bytes)
        .unwrap()
        .build()
        .unwrap()
        .map(Result::unwrap)
        .collect()
}

/// Every live file has a valid entry in the segment its name points at: same size and
/// row count, and exactly the scheme-1 hashes of the keys read back from the file.
/// Returns the segments the live files name.
async fn check_entries(table: &DeltaTable, partitioned: bool) -> BTreeSet<SegmentId> {
    let pks = vec!["pk".to_string()];
    let types = vec![DataType::Utf8];
    let pcol = partitioned.then_some("p");
    let signature = persisted_signature(&pks, &types, pcol).unwrap();
    let hasher = KeyHasher::new(&types).unwrap();
    let store = table.object_store();
    let mut segments = BTreeSet::new();
    for view in table.snapshot().unwrap().log_data().iter() {
        // Entries record the path as the Add wrote it, not the decoded form.
        #[allow(deprecated)]
        let path = view.add_action().path;
        let (segment, _) =
            parse_data_file(&path).unwrap_or_else(|| panic!("{path} is not named after a segment"));
        segments.insert(segment);
        let read = read_whole_segment(&store, segment, signature)
            .await
            .unwrap_or_else(|e| panic!("segment of {path}: {e}"));
        let want = match pcol {
            None => Partition::Unpartitioned,
            Some(_) => match view
                .remove_action(false)
                .partition_values
                .and_then(|pv| pv.get("p").cloned().flatten())
            {
                Some(v) if !v.is_empty() => Partition::Value(v),
                _ => Partition::Null,
            },
        };
        let entry = read
            .blocks
            .iter()
            .filter(|b| b.partition == want)
            .flat_map(|b| &b.entries)
            .find(|e| e.path == path)
            .unwrap_or_else(|| panic!("no entry for {path}"));
        let (mut hashes, mut file_rows) = (Vec::new(), 0u64);
        for batch in read_file(table, &path).await {
            let col = batch.column_by_name("pk").unwrap().clone();
            hasher
                .hash_columns(&[col], batch.num_rows(), &mut hashes)
                .unwrap();
            file_rows += batch.num_rows() as u64;
        }
        hashes.sort_unstable();
        hashes.dedup();
        assert_eq!(entry.hashes, hashes, "{path}");
        assert_eq!(entry.num_rows, file_rows, "{path}");
        assert_eq!(entry.file_size, view.size() as u64, "{path}");
    }
    segments
}

/// The v1 segment objects in the table directory.
fn segment_files(dir: &std::path::Path) -> BTreeSet<String> {
    let Ok(entries) = std::fs::read_dir(dir.join(FORMAT_DIR)) else {
        return BTreeSet::new();
    };
    entries
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect()
}

fn segment_name(segment: SegmentId) -> String {
    segment_path(segment)
        .as_ref()
        .rsplit('/')
        .next()
        .unwrap()
        .to_string()
}

// ---- compaction --------------------------------------------------------------------

/// With keys and any writing mode, every output is named after its bin's segment and
/// has an exact entry; the rows are what they were; an upsert in mode `On` then decides
/// every candidate from the index without probing.
#[tokio::test]
async fn compaction_with_keys_indexes_every_output() {
    for (partitioned, mode) in [
        (true, PkIndexMode::Write),
        (true, PkIndexMode::On),
        (false, PkIndexMode::Shadow),
    ] {
        let dir = tempfile::tempdir().unwrap();
        let parts: &[Option<&str>] = if partitioned {
            &[Some("x"), Some("a b/c=d%e"), None, Some("ü")]
        } else {
            &[]
        };
        let table = fragmented(dir.path(), parts, 4).await;
        let before = read_rows(&table).await;

        let (stats, after) = run(&table, compact_opts(true, mode, None)).await;
        let ctx = format!("partitioned={partitioned} {mode}: {stats:?}");
        assert_eq!(stats.bins, parts.len().max(1), "{ctx}");
        assert_eq!(stats.pk_index_segments_written, stats.bins, "{ctx}");
        assert_eq!(stats.pk_index_entries_written, stats.files_added, "{ctx}");
        assert_eq!(stats.pk_index_write_failures, 0, "{ctx}");
        assert_eq!(read_rows(&after).await, before, "{ctx}");

        let segments = check_entries(&reopen(dir.path()).await, partitioned).await;
        assert_eq!(segments.len(), stats.bins, "one segment per bin: {ctx}");
        let on_disk = segment_files(dir.path());
        let named: BTreeSet<String> = segments.into_iter().map(segment_name).collect();
        assert_eq!(on_disk, named, "{ctx}");

        let mut h = handle(dir.path()).await;
        let s = schema(partitioned);
        let p = parts.first().copied().flatten();
        let stats = upsert(
            &mut h,
            rows(&s, "k0-", 5..8, 99, p, false),
            upsert_opts(partitioned, PkIndexMode::On, None),
        )
        .await;
        assert_eq!(stats.files_probed, 0, "{ctx}: {stats:?}");
        assert_eq!(stats.files_index_unknown, 0, "{ctx}: {stats:?}");
        assert_eq!(stats.files_index_hit, 1, "{ctx}: {stats:?}");
        assert_eq!(stats.rows_updated, 3, "{ctx}: {stats:?}");
    }
}

/// Without keys, or with mode `Off`, compaction writes UUIDv4 names and no index.
#[tokio::test]
async fn compaction_without_the_index_writes_no_segment() {
    for (keys, mode) in [
        (false, PkIndexMode::On),
        (true, PkIndexMode::Off),
        (false, PkIndexMode::Off),
    ] {
        let dir = tempfile::tempdir().unwrap();
        let table = fragmented(dir.path(), &[Some("x"), Some("y")], 3).await;
        let (stats, after) = run(&table, compact_opts(keys, mode, None)).await;
        assert_eq!(stats.bins, 2);
        assert_eq!(
            (
                stats.pk_index_segments_written,
                stats.pk_index_entries_written,
                stats.pk_index_write_failures
            ),
            (0, 0, 0)
        );
        for view in after.snapshot().unwrap().log_data().iter() {
            assert!(parse_data_file(view.path().as_ref()).is_none());
        }
        assert!(!dir.path().join(INDEX_DIR).exists(), "{keys} {mode}");
    }
}

/// An unknown key column is the caller's mistake, refused before anything is written.
#[tokio::test]
async fn compaction_refuses_an_unknown_key_column() {
    let dir = tempfile::tempdir().unwrap();
    let table = fragmented(dir.path(), &[Some("x")], 3).await;
    let mut o = compact_opts(true, PkIndexMode::Write, None);
    o.primary_keys = vec!["nope".to_string()];
    let err = compact(&table, o).await.unwrap_err();
    assert!(err.to_string().contains("nope"), "{err}");
    assert_eq!(reopen(dir.path()).await.version(), table.version());
}

/// A bin that loses a file to a concurrent upsert is dropped with its outputs and its
/// segment; the bin that lands keeps its segment.
#[tokio::test]
async fn a_dropped_bin_deletes_its_segment() {
    let dir = tempfile::tempdir().unwrap();
    let stale = fragmented(dir.path(), &[Some("x"), Some("y")], 3).await;
    let mut h = handle(dir.path()).await;
    let s = schema(true);
    upsert(
        &mut h,
        rows(&s, "k0-", 5..6, 777, Some("x"), false),
        upsert_opts(true, PkIndexMode::Off, None),
    )
    .await;

    let mut o = compact_opts(true, PkIndexMode::Write, None);
    o.max_replan_rounds = 0;
    let (stats, _) = run(&stale, o).await;
    assert_eq!((stats.bins, stats.bins_dropped), (1, 1), "{stats:?}");
    assert_eq!(stats.pk_index_segments_written, 1, "{stats:?}");

    let fresh = reopen(dir.path()).await;
    let named: BTreeSet<String> = fresh
        .snapshot()
        .unwrap()
        .log_data()
        .iter()
        .filter_map(|v| parse_data_file(v.path().as_ref()).map(|(s, _)| segment_name(s)))
        .collect();
    assert_eq!(named.len(), 1);
    assert_eq!(segment_files(dir.path()), named);
}

/// After a compaction commit the probe cache holds no entry for a removed file and, with
/// the index, holds the outputs' hashes; without the index it only forgets.
#[tokio::test]
async fn the_probe_cache_follows_compaction_commits() {
    for mode in [PkIndexMode::Write, PkIndexMode::Off] {
        let dir = tempfile::tempdir().unwrap();
        fragmented(dir.path(), &[Some("x"), Some("y")], 3).await;
        let cache = Arc::new(ProbeCache::new(64 << 20));
        let mut h = handle(dir.path()).await;
        let s = schema(true);
        // Keys inside every file's range that no file holds (those rows have a NULL
        // key): every file is probed and cached.
        for (prefix, p) in [("k0-", "x"), ("k1-", "y")] {
            upsert(
                &mut h,
                keyed(&s, prefix, &[3, 24, 45], 1, Some(p)),
                upsert_opts(true, PkIndexMode::Off, Some(cache.clone())),
            )
            .await;
        }
        assert!(cache.stats().entries >= 6, "{:?}", cache.stats());

        let table = reopen(dir.path()).await;
        let (stats, _) = run(&table, compact_opts(true, mode, Some(cache.clone()))).await;
        assert_eq!(stats.files_added, 2, "{stats:?}");
        let want = if mode.writes() { stats.files_added } else { 0 };
        assert_eq!(cache.stats().entries, want, "{mode}: {:?}", cache.stats());

        // The cache answers for the outputs: nothing is probed.
        let stats = upsert(
            &mut h,
            keyed(&s, "k0-", &[10], 1, Some("x")),
            upsert_opts(true, PkIndexMode::Off, Some(cache.clone())),
        )
        .await;
        if mode.writes() {
            assert_eq!(
                (stats.files_probed, stats.files_probe_cached),
                (0, 1),
                "{stats:?}"
            );
        } else {
            assert_eq!(stats.files_probed, 1, "{stats:?}");
        }
    }
}

// ---- gc ----------------------------------------------------------------------------

async fn put(table: &DeltaTable, path: &str, bytes: &'static [u8]) {
    table
        .object_store()
        .put(&Path::from(path), PutPayload::from_static(bytes))
        .await
        .unwrap();
}

/// A segment for a random id with one entry, as an attempt that never committed leaves.
async fn put_unreferenced_segment(table: &DeltaTable) -> String {
    let segment = SegmentId::random();
    let mut b = SegmentBuilder::new(segment, 1);
    b.add(
        Partition::Unpartitioned,
        deltalite_core::pkindex::format::Entry {
            kind: deltalite_core::pkindex::format::EntryKind::Written,
            path: "part-00000-x-c000.snappy.parquet".into(),
            file_size: 1,
            num_rows: 1,
            hashes: vec![1],
        },
    );
    table
        .object_store()
        .put(&segment_path(segment), PutPayload::from_bytes(b.finish(0)))
        .await
        .unwrap();
    segment_name(segment)
}

/// Referenced segments and foreign objects stay; an unreferenced segment goes only when
/// it is older than `min_age`, and a dry run deletes nothing. The segment of a file a
/// later upsert rewrote is unreferenced, and the index works after GC.
#[tokio::test]
async fn gc_deletes_only_old_unreferenced_segments() {
    let dir = tempfile::tempdir().unwrap();
    create(dir.path(), false).await;
    let mut h = handle(dir.path()).await;
    let s = schema(false);
    let write = || upsert_opts(false, PkIndexMode::Write, None);
    upsert(&mut h, rows(&s, "k", 0..10, 1, None, false), write()).await;
    let first = segment_files(dir.path());
    assert_eq!(first.len(), 1);
    // Rewrites the only file: the first segment loses its last live file.
    upsert(&mut h, rows(&s, "k", 0..10, 2, None, false), write()).await;
    let live = check_entries(h.table(), false).await;
    assert_eq!(live.len(), 1);
    let live_name = segment_name(*live.iter().next().unwrap());
    assert!(!first.contains(&live_name));
    let in_flight = put_unreferenced_segment(h.table()).await;
    for foreign in [
        "_deltalite_pk_index/v2/abc.dpki",
        "_deltalite_pk_index/v1/readme.txt",
        "_deltalite_pk_index/v1/0123.dpki",
        "_deltalite_pk_index/notes",
    ] {
        put(h.table(), foreign, b"x").await;
    }
    let all_before = segment_files(dir.path());

    let young = h
        .pk_index_gc(Duration::from_secs(3600), false)
        .await
        .unwrap();
    let base = GcStats {
        listed: 7,
        referenced: 1,
        kept_unknown: 4,
        ..Default::default()
    };
    assert_eq!(
        young,
        GcStats {
            kept_young: 2,
            ..base
        }
    );

    let dry = h.pk_index_gc(Duration::ZERO, true).await.unwrap();
    assert_eq!(dry.deleted, 2, "{dry:?}");
    assert!(dry.bytes_deleted > 0, "{dry:?}");
    assert_eq!(
        segment_files(dir.path()),
        all_before,
        "a dry run deletes nothing"
    );

    let done = h.pk_index_gc(Duration::ZERO, false).await.unwrap();
    assert_eq!(done, dry);
    let after = segment_files(dir.path());
    assert!(after.contains(&live_name));
    assert!(!after.contains(first.iter().next().unwrap()));
    assert!(!after.contains(&in_flight));
    assert!(after.contains("readme.txt") && after.contains("0123.dpki"));
    assert!(dir.path().join("_deltalite_pk_index/v2/abc.dpki").exists());
    assert!(dir.path().join("_deltalite_pk_index/notes").exists());

    let again = h.pk_index_gc(Duration::ZERO, false).await.unwrap();
    assert_eq!(again, GcStats { listed: 5, ..base });
    let stats = upsert(
        &mut h,
        rows(&s, "k", 3..4, 3, None, false),
        upsert_opts(false, PkIndexMode::On, None),
    )
    .await;
    assert_eq!(
        (stats.files_probed, stats.files_index_hit),
        (0, 1),
        "{stats:?}"
    );
}

/// A table without an index directory lists nothing and deletes nothing.
#[tokio::test]
async fn gc_of_a_table_without_an_index_is_a_no_op() {
    let dir = tempfile::tempdir().unwrap();
    fragmented(dir.path(), &[Some("x")], 2).await;
    let stats = pk_index_gc(&reopen(dir.path()).await, Duration::ZERO, false)
        .await
        .unwrap();
    assert_eq!(stats, GcStats::default());
}

/// GC with its default age runs while upserts and a compaction write segments and
/// commit: every live file keeps a valid entry, since a segment PUT and its commit are
/// far less than `min_age` apart.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn gc_racing_writers_never_deletes_a_live_segment() {
    let dir = tempfile::tempdir().unwrap();
    create(dir.path(), true).await;
    let s = schema(true);
    let writer = {
        let dir = dir.path().to_path_buf();
        let s = s.clone();
        tokio::spawn(async move {
            let mut h = handle(&dir).await;
            for round in 0..12usize {
                let p = ["x", "y", "z"][round % 3];
                upsert(
                    &mut h,
                    rows(
                        &s,
                        "k",
                        round * 5..round * 5 + 20,
                        round as i64,
                        Some(p),
                        true,
                    ),
                    upsert_opts(true, PkIndexMode::Write, None),
                )
                .await;
                if round % 4 == 3 {
                    let table = reopen(&dir).await;
                    run(&table, compact_opts(true, PkIndexMode::Write, None)).await;
                }
            }
        })
    };
    let gc = {
        let dir = dir.path().to_path_buf();
        tokio::spawn(async move {
            let mut h = handle(&dir).await;
            let mut runs = 0usize;
            while runs < 200 {
                h.pk_index_gc(Duration::from_secs(24 * 3600), false)
                    .await
                    .unwrap();
                runs += 1;
                tokio::task::yield_now().await;
            }
        })
    };
    writer.await.unwrap();
    gc.abort();
    let table = reopen(dir.path()).await;
    check_entries(&table, true).await;

    // Once the writers are done, an age of zero leaves exactly the live segments.
    let stats = pk_index_gc(&table, Duration::ZERO, false).await.unwrap();
    assert_eq!(stats.errors, 0);
    let live: HashSet<String> = check_entries(&table, true)
        .await
        .into_iter()
        .map(segment_name)
        .collect();
    let on_disk: HashSet<String> = segment_files(dir.path()).into_iter().collect();
    assert_eq!(on_disk, live);
}

/// With the partition column in the key, compaction rebuilds a NULL partition value as an
/// Arrow NULL, while an upsert that selects the NULL partition with `""` probes the key
/// component as `""`. Entries hashed from the compacted rows would say the file holds no
/// key, so compaction must not index such files.
#[tokio::test]
async fn compaction_does_not_index_files_whose_key_holds_the_partition_column() {
    let keys = vec!["pk".to_string(), "p".to_string()];
    for mode in [PkIndexMode::On, PkIndexMode::Shadow] {
        let dir = tempfile::tempdir().unwrap();
        let table = fragmented(dir.path(), &[None], 3).await;
        let mut o = compact_opts(false, mode, None);
        o.primary_keys = keys.clone();
        let (stats, _) = run(&table, o).await;
        assert!(stats.files_removed > 1, "{mode}: {stats:?}");
        assert_eq!(stats.pk_index_entries_written, 0, "{mode}: {stats:?}");

        let mut h = handle(dir.path()).await;
        let mut opts = upsert_opts(true, mode, None);
        opts.primary_keys = keys.clone();
        let s = schema(true);
        let up = upsert(&mut h, keyed(&s, "k0-", &[0, 1, 2], 99, Some("")), opts).await;
        assert_eq!(up.rows_updated, 3, "{mode}: {up:?}");
        assert_eq!(up.pk_index_shadow_false_negatives, 0, "{mode}");
        let rows = read_rows(&reopen(dir.path()).await).await;
        let k0 = rows
            .iter()
            .filter(|(_, pk, _)| pk.as_deref() == Some("k0-000000"))
            .count();
        assert_eq!(k0, 1, "{mode}: {rows:?}");
    }
}

#[tokio::test]
async fn gc_refuses_an_age_past_the_date_range_instead_of_panicking() {
    let dir = tempfile::tempdir().unwrap();
    create(dir.path(), false).await;
    let mut h = handle(dir.path()).await;
    // Fits `chrono::Duration`, but now minus it is before the earliest date.
    let age = Duration::from_secs(3600 * 10_000_000_000);
    let err = h.pk_index_gc(age, true).await.unwrap_err();
    assert!(err.to_string().contains("out of range"), "{err}");
}
