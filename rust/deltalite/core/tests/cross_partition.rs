//! `UpsertOptions::match_across_partitions`: a row's identity is its primary key alone.
//! Every case runs with the PK index off, on and in shadow mode, each with and without a
//! probe cache, and checks the table's rows against a model of what MERGE with a key-only
//! predicate leaves.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;

use arrow_array::{Array, ArrayRef, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema, SchemaRef};
use deltalake::kernel::{DataType as KernelType, StructField};
use deltalake::operations::create::CreateBuilder;
use deltalake::writer::{DeltaWriter, RecordBatchWriter};
use deltalake::Path;
use deltalite_core::errors::Error;
use deltalite_core::handle::TableHandle;
use deltalite_core::limits::ProcessLimits;
use deltalite_core::pkindex::PkIndexMode;
use deltalite_core::table::MultipartConfig;
use deltalite_core::upsert::{UpsertOptions, UpsertStats};
use deltalite_core::ProbeCache;
use object_store::ObjectStoreExt;
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;

const MODES: [PkIndexMode; 3] = [PkIndexMode::Off, PkIndexMode::On, PkIndexMode::Shadow];

/// Every (index mode, probe cache) pair a case runs under.
fn configs() -> Vec<(PkIndexMode, bool)> {
    MODES
        .into_iter()
        .flat_map(|m| [(m, false), (m, true)])
        .collect()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Layout {
    Partitioned,
    Unpartitioned,
}

fn schema() -> SchemaRef {
    Arc::new(Schema::new(vec![
        Field::new("id", DataType::Int64, true),
        Field::new("v", DataType::Int64, true),
        Field::new("p", DataType::Utf8, true),
    ]))
}

/// A source or stored row: (key, value, partition). A `None` key never matches.
type Row = (Option<i64>, i64, String);

fn batch(rows: &[Row]) -> RecordBatch {
    RecordBatch::try_new(
        schema(),
        vec![
            Arc::new(Int64Array::from(
                rows.iter().map(|r| r.0).collect::<Vec<_>>(),
            )),
            Arc::new(Int64Array::from(
                rows.iter().map(|r| r.1).collect::<Vec<_>>(),
            )),
            Arc::new(StringArray::from(
                rows.iter().map(|r| r.2.as_str()).collect::<Vec<_>>(),
            )),
        ],
    )
    .unwrap()
}

fn row(k: i64, v: i64, p: &str) -> Row {
    (Some(k), v, p.to_string())
}

struct Table {
    handle: TableHandle,
    mode: PkIndexMode,
    cache: Option<Arc<ProbeCache>>,
    _dir: tempfile::TempDir,
}

impl Table {
    async fn new(layout: Layout, mode: PkIndexMode, cache: bool) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let mut create = CreateBuilder::new()
            .with_location(dir.path().to_str().unwrap())
            .with_columns(vec![
                StructField::new("id", KernelType::LONG, true),
                StructField::new("v", KernelType::LONG, true),
                StructField::new("p", KernelType::STRING, true),
            ]);
        if layout == Layout::Partitioned {
            create = create.with_partition_columns(vec!["p".to_string()]);
        }
        create.await.unwrap();
        let handle = TableHandle::open(dir.path().to_string_lossy().into_owned(), HashMap::new())
            .await
            .unwrap();
        Self {
            handle,
            mode,
            cache: cache.then(|| Arc::new(ProbeCache::new(64 << 20))),
            _dir: dir,
        }
    }

    fn opts(&self, across: bool) -> UpsertOptions {
        UpsertOptions {
            primary_keys: vec!["id".to_string()],
            limits: Arc::new(ProcessLimits::with_fetch(8, 16, 256 << 20, 256 << 20)),
            target_file_size: Some(2 * 1024),
            probe_cache: self.cache.clone(),
            pk_index: self.mode,
            match_across_partitions: across,
            ..Default::default()
        }
    }

    async fn upsert_with(
        &mut self,
        rows: &[Row],
        opts: UpsertOptions,
    ) -> Result<UpsertStats, Error> {
        self.handle
            .upsert(
                vec![batch(rows)],
                schema(),
                opts,
                MultipartConfig::default(),
            )
            .await
    }

    async fn upsert(&mut self, rows: &[Row], across: bool) -> UpsertStats {
        let opts = self.opts(across);
        let stats = self.upsert_with(rows, opts).await.unwrap();
        assert_eq!(
            stats.pk_index_shadow_false_negatives, 0,
            "{:?}: the index missed a key",
            self.mode
        );
        stats
    }

    /// Rows written by delta-rs itself: UUIDv4 names, no index entry.
    async fn write_foreign(&mut self, rows: &[Row]) {
        let mut table = self.handle.table().clone();
        let mut w = RecordBatchWriter::for_table(&table).unwrap();
        w.write(batch(rows)).await.unwrap();
        w.flush_and_commit(&mut table).await.unwrap();
        self.handle.refresh().await.unwrap();
    }

    /// Live file paths by partition value.
    fn files(&self) -> BTreeMap<String, BTreeSet<String>> {
        let mut out: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
        for f in self.handle.files().unwrap() {
            let p = f
                .partition_values
                .get("p")
                .cloned()
                .flatten()
                .unwrap_or_default();
            out.entry(p).or_default().insert(f.path);
        }
        out
    }

    /// Every live row, sorted. The partition comes from the file's partition value when
    /// the table is partitioned.
    async fn rows(&self) -> Vec<Row> {
        let store = self.handle.table().object_store();
        let mut out = Vec::new();
        for f in self.handle.files().unwrap() {
            let bytes = store
                .get(&Path::parse(&f.path).unwrap())
                .await
                .unwrap()
                .bytes()
                .await
                .unwrap();
            let reader = ParquetRecordBatchReaderBuilder::try_new(bytes)
                .unwrap()
                .build()
                .unwrap();
            for b in reader {
                let b = b.unwrap();
                let col = |name: &str| -> Option<ArrayRef> {
                    b.schema().index_of(name).ok().map(|i| b.column(i).clone())
                };
                let id = col("id").unwrap();
                let id = id.as_any().downcast_ref::<Int64Array>().unwrap();
                let v = col("v").unwrap();
                let v = v.as_any().downcast_ref::<Int64Array>().unwrap();
                let stored_p = col("p");
                for i in 0..b.num_rows() {
                    let p = match &stored_p {
                        Some(p) => p
                            .as_any()
                            .downcast_ref::<StringArray>()
                            .unwrap()
                            .value(i)
                            .to_string(),
                        None => f.partition_values.get("p").cloned().flatten().unwrap(),
                    };
                    out.push(((!id.is_null(i)).then(|| id.value(i)), v.value(i), p));
                }
            }
        }
        out.sort();
        out
    }
}

/// What MERGE with predicate `t.id = s.id` (no partition column) leaves, except that
/// a key stored twice is replaced once (see `pre_existing_duplicates`).
#[derive(Default)]
struct Model {
    keyed: BTreeMap<i64, (i64, String)>,
    unkeyed: Vec<Row>,
}

impl Model {
    /// Apply a batch; returns the source keys that matched a stored row.
    fn apply(&mut self, rows: &[Row]) -> usize {
        let mut matched = 0;
        for r in rows {
            match r.0 {
                Some(k) => {
                    matched += usize::from(self.keyed.insert(k, (r.1, r.2.clone())).is_some())
                }
                None => self.unkeyed.push(r.clone()),
            }
        }
        matched
    }

    fn rows(&self) -> Vec<Row> {
        let mut out: Vec<Row> = self
            .keyed
            .iter()
            .map(|(k, (v, p))| (Some(*k), *v, p.clone()))
            .chain(self.unkeyed.iter().cloned())
            .collect();
        out.sort();
        out
    }
}

fn ctx(mode: PkIndexMode, cache: bool) -> String {
    format!("mode {mode}, cache {cache}")
}

#[tokio::test]
async fn a_key_moves_to_its_new_partition() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a"), row(2, 20, "a"), row(3, 30, "b")], false)
            .await;
        let s = t.upsert(&[row(1, 11, "b")], true).await;
        assert_eq!(
            t.rows().await,
            vec![row(1, 11, "b"), row(2, 20, "a"), row(3, 30, "b")],
            "{c}"
        );
        assert_eq!((s.rows_updated, s.rows_inserted), (1, 0), "{c}");
        assert_eq!(
            (s.partitions_touched, s.partitions_matched_only),
            (2, 1),
            "{c}"
        );
    }
}

#[tokio::test]
async fn a_mixed_batch_moves_keeps_inserts_and_never_matches_null_keys() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        let mut model = Model::default();
        let seed: Vec<Row> = (0..12)
            .map(|k| row(k, k * 10, ["a", "b", "c"][k as usize % 3]))
            .collect();
        t.upsert(&seed, false).await;
        model.apply(&seed);
        t.write_foreign(&[row(100, 1, "c"), row(101, 1, "d")]).await;
        model.apply(&[row(100, 1, "c"), row(101, 1, "d")]);

        let batch = vec![
            row(0, 7, "b"),   // moves a -> b
            row(1, 7, "b"),   // stays in b
            row(5, 7, "a"),   // moves c -> a
            row(101, 7, "a"), // moves a foreign file's key d -> a
            row(50, 7, "c"),  // new
            (None, 7, "a".to_string()),
            (None, 8, "d".to_string()),
        ];
        let matched = model.apply(&batch);
        let s = t.upsert(&batch, true).await;
        assert_eq!(t.rows().await, model.rows(), "{c}");
        assert_eq!(s.rows_updated, matched, "{c}");
        assert_eq!(s.rows_inserted, batch.len() - matched, "{c}");
        assert_eq!(s.null_pk_rows, 2, "{c}");
        assert_eq!(s.source_rows, batch.len(), "{c}");
        // Every partition that lost a row also receives one.
        assert_eq!(s.partitions_matched_only, 0, "{c}");
    }
}

#[tokio::test]
async fn a_key_twice_in_one_batch_is_an_error_across_partitions() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], false).await;
        let before = (t.handle.version(), t.rows().await);
        let opts = t.opts(true);
        let err = t
            .upsert_with(&[row(7, 1, "a"), row(7, 2, "b")], opts)
            .await
            .unwrap_err();
        assert!(
            err.to_string().contains("duplicate primary-key"),
            "{c}: {err}"
        );
        assert_eq!((t.handle.version(), t.rows().await), before, "{c}");
        // Partition-scoped, the same batch is two different rows.
        t.upsert(&[row(7, 1, "a"), row(7, 2, "b")], false).await;
    }
}

#[tokio::test]
async fn order_columns_are_unsupported_where_the_option_applies() {
    for layout in [Layout::Partitioned, Layout::Unpartitioned] {
        let mut t = Table::new(layout, PkIndexMode::Off, false).await;
        t.upsert(&[row(1, 10, "a")], false).await;
        let mut opts = t.opts(true);
        opts.order_columns = vec!["v".to_string()];
        let result = t.upsert_with(&[row(1, 11, "b")], opts).await;
        match layout {
            Layout::Partitioned => {
                assert!(
                    matches!(&result, Err(Error::Unsupported(m)) if m.contains("order_columns")),
                    "{result:?}"
                );
                assert_eq!(t.rows().await, vec![row(1, 10, "a")]);
            }
            // The option has no effect there, so the guard runs as usual.
            Layout::Unpartitioned => {
                result.unwrap();
                assert_eq!(t.rows().await, vec![row(1, 11, "b")]);
            }
        }
    }
}

#[tokio::test]
async fn the_option_changes_nothing_where_identity_already_implies_the_partition() {
    // (layout, primary keys): an unpartitioned table, and a key holding the partition column.
    let cases: [(Layout, &[&str]); 2] = [
        (Layout::Unpartitioned, &["id"]),
        (Layout::Partitioned, &["id", "p"]),
    ];
    for (layout, keys) in cases {
        for (mode, cache) in configs() {
            let c = format!("{layout:?} {keys:?} {}", ctx(mode, cache));
            let mut on = Table::new(layout, mode, cache).await;
            let mut off = Table::new(layout, mode, cache).await;
            let batches = [
                vec![row(1, 10, "a"), row(2, 20, "b"), row(3, 30, "a")],
                vec![row(1, 11, "b"), row(3, 31, "a"), (None, 1, "b".to_string())],
                vec![row(2, 22, "a"), row(4, 40, "b")],
            ];
            for rows in &batches {
                let mut with = on.opts(true);
                with.primary_keys = keys.iter().map(|k| k.to_string()).collect();
                let mut without = off.opts(false);
                without.primary_keys = with.primary_keys.clone();
                let a = on.upsert_with(rows, with).await.unwrap();
                let b = off.upsert_with(rows, without).await.unwrap();
                let shape = |s: &UpsertStats| {
                    (
                        s.rows_updated,
                        s.rows_inserted,
                        s.rows_copied,
                        s.files_removed,
                        s.files_added,
                        s.partitions_touched,
                        s.partitions_matched_only,
                    )
                };
                assert_eq!(shape(&a), shape(&b), "{c}");
                assert_eq!(on.rows().await, off.rows().await, "{c}");
            }
        }
    }
}

#[tokio::test]
async fn pre_existing_duplicates_across_partitions_are_all_replaced_by_one_row() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        // Partition-scoped upserts allow one key in two partitions.
        t.upsert(&[row(5, 1, "a"), row(5, 2, "b"), row(6, 3, "b")], false)
            .await;
        let s = t.upsert(&[row(5, 9, "c")], true).await;
        // MERGE would leave two copies of (5, 9) in a and b; deltalite keeps one, in c.
        assert_eq!(t.rows().await, vec![row(5, 9, "c"), row(6, 3, "b")], "{c}");
        assert_eq!((s.rows_updated, s.rows_inserted), (2, 0), "{c}");
        assert_eq!(
            (s.partitions_touched, s.partitions_matched_only),
            (3, 2),
            "{c}"
        );
    }
}

#[tokio::test]
async fn a_match_only_partition_is_rewritten_and_the_others_keep_their_files() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        let seed: Vec<Row> = (0..30)
            .map(|k| row(k, k, ["a", "b", "c", "d"][k as usize % 4]))
            .collect();
        t.upsert(&seed, false).await;
        t.write_foreign(&[row(200, 1, "e"), row(201, 1, "e")]).await;
        let before = t.files();

        // Key 4 lives in a; the batch only writes to b. Key 1 stays in b.
        let s = t.upsert(&[row(4, 99, "b"), row(1, 99, "b")], true).await;
        let after = t.files();
        for p in ["c", "d", "e"] {
            assert_eq!(after[p], before[p], "{c}: partition {p} was rewritten");
        }
        assert_ne!(after["a"], before["a"], "{c}");
        let rows = t.rows().await;
        assert!(rows.contains(&row(4, 99, "b")), "{c}");
        assert!(!rows.iter().any(|r| r.0 == Some(4) && r.2 == "a"), "{c}");
        assert_eq!(rows.len(), 32, "{c}");
        assert_eq!((s.rows_updated, s.rows_inserted), (2, 0), "{c}");
        assert_eq!(
            (s.partitions_touched, s.partitions_matched_only),
            (2, 1),
            "{c}"
        );

        // A match-only partition that loses its only row ends with no file.
        t.upsert(&[row(200, 5, "a"), row(201, 5, "a")], true).await;
        assert!(!t.files().contains_key("e"), "{c}");
    }
}

/// Deterministic pseudo-random numbers.
struct Lcg(u64);

impl Lcg {
    fn next(&mut self, below: u64) -> u64 {
        self.0 = self
            .0
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        (self.0 >> 33) % below.max(1)
    }
}

#[tokio::test]
async fn random_batches_match_the_model() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        let mut model = Model::default();
        let mut rng = Lcg(0x5eed);
        let foreign: Vec<Row> = (0..20)
            .map(|k| row(1000 + k, 0, ["p0", "p3"][k as usize % 2]))
            .collect();
        t.write_foreign(&foreign).await;
        model.apply(&foreign);
        let mut total = UpsertStats::default();
        for round in 0..10i64 {
            let mut keys: Vec<i64> = (0..25).map(|_| rng.next(80) as i64).collect();
            keys.extend((0..3).map(|_| 1000 + rng.next(20) as i64));
            keys.sort_unstable();
            keys.dedup();
            let mut rows: Vec<Row> = keys
                .iter()
                .map(|&k| row(k, round * 1000 + k, &format!("p{}", rng.next(5))))
                .collect();
            for _ in 0..rng.next(3) {
                rows.push((None, round, format!("p{}", rng.next(5))));
            }
            let matched = model.apply(&rows);
            let s = t.upsert(&rows, true).await;
            assert_eq!(t.rows().await, model.rows(), "{c} round {round}");
            assert_eq!(s.rows_updated, matched, "{c} round {round}");
            assert_eq!(s.rows_inserted, rows.len() - matched, "{c} round {round}");
            if mode == PkIndexMode::On && !cache && round > 0 {
                // Every live file is indexed: written, or learned in an earlier round.
                assert_eq!(s.files_probed, 0, "{c} round {round}: {s:?}");
            }
            total.partitions_matched_only += s.partitions_matched_only;
            total.files_index_skipped += s.files_index_skipped;
            total.files_probe_cached += s.files_probe_cached;
            total.files_carried_over += s.files_carried_over;
        }
        // The batches move keys out of partitions they do not write to, and the files
        // that hold none of their keys are left alone, decided by the index or the
        // cache where there is one.
        assert!(total.partitions_matched_only > 0, "{c}");
        assert!(total.files_carried_over > 0, "{c}");
        if cache {
            assert!(total.files_probe_cached > 0, "{c}");
        } else if mode != PkIndexMode::Off {
            assert!(total.files_index_skipped > 0, "{c}");
        }
    }
}

/// Two calls that each insert the same new key into a different partition read disjoint
/// partitions, so a partition-scoped conflict check lets both commit and the key ends up
/// twice. A cross-partition upsert planned on a stale snapshot must refuse to commit, and
/// the handle's retry, planned on the new snapshot, replaces the other call's row.
#[tokio::test]
async fn a_stale_cross_partition_upsert_conflicts_instead_of_duplicating_a_key() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], true).await;
        let stale = t.handle.table().clone();

        // Another writer inserts key 5 into partition "b" after `stale` was read.
        t.upsert(&[row(5, 50, "b")], true).await;

        let err = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(5, 51, "c")])],
            schema(),
            t.opts(true),
        )
        .await
        .expect_err("a commit planned before the concurrent insert must not land");
        assert!(matches!(err, Error::Conflict(_)), "{c}: {err:?}");

        t.handle.refresh().await.unwrap();
        t.upsert(&[row(5, 51, "c")], true).await;
        assert_eq!(
            t.rows().await,
            vec![row(1, 10, "a"), row(5, 51, "c")],
            "{c}"
        );
    }
}

/// A commit that landed after the plan but holds no key of the batch does not force a new
/// plan: the upsert commits the same actions on the new version. Keys 4 and 6 bracket the
/// batch key 5, so the Add stats cannot rule the new file out and its key column is read.
#[tokio::test]
async fn a_concurrent_commit_without_a_batch_key_does_not_force_a_new_plan() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], true).await;
        let stale = t.handle.table().clone();

        t.upsert(&[row(4, 40, "b"), row(6, 60, "b")], true).await;

        let stats = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(5, 50, "c")])],
            schema(),
            t.opts(true),
        )
        .await
        .unwrap_or_else(|e| panic!("{c}: the commit must land on the new version: {e:?}"));
        assert_eq!((stats.rows_updated, stats.rows_inserted), (0, 1), "{c}");

        t.handle.refresh().await.unwrap();
        assert_eq!(
            t.rows().await,
            vec![
                row(1, 10, "a"),
                row(4, 40, "b"),
                row(5, 50, "c"),
                row(6, 60, "b")
            ],
            "{c}"
        );
    }
}

/// A concurrent commit that rewrote a file this upsert also rewrites leaves the upsert's
/// Remove pointing at a dead file, so it must plan again.
#[tokio::test]
async fn a_concurrent_rewrite_of_a_file_this_upsert_rewrites_conflicts() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a"), row(2, 20, "a")], true).await;
        let stale = t.handle.table().clone();

        // Rewrites the file that holds keys 1 and 2.
        t.upsert(&[row(2, 21, "a")], true).await;

        let err = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(1, 11, "b")])],
            schema(),
            t.opts(true),
        )
        .await
        .expect_err("the planned rewrite removes a file that is no longer live");
        assert!(matches!(err, Error::Conflict(_)), "{c}: {err:?}");

        t.handle.refresh().await.unwrap();
        t.upsert(&[row(1, 11, "b")], true).await;
        assert_eq!(
            t.rows().await,
            vec![row(1, 11, "b"), row(2, 21, "a")],
            "{c}"
        );
    }
}

/// Compact the files of partition `value` of `t`'s table with deltalite's compaction.
async fn compact_partition(t: &mut Table, value: &str) {
    let table = t.handle.table().clone();
    let opts = deltalite_core::CompactOptions {
        partitions: Some(vec![value.to_string()]),
        limits: Arc::new(ProcessLimits::with_fetch(8, 16, 256 << 20, 256 << 20)),
        ..Default::default()
    };
    let (stats, _) = deltalite_core::compact(&table, opts).await.unwrap();
    assert!(stats.files_removed > 1, "nothing compacted: {stats:?}");
    t.handle.refresh().await.unwrap();
}

/// A compaction of a partition the upsert does not rewrite lands first. Its output holds
/// keys 4 and 6, which bracket the batch key 5, so the probe reads it and finds no batch
/// key: the upsert commits on the new version without a new plan.
#[tokio::test]
async fn a_concurrent_compaction_of_other_files_does_not_force_a_new_plan() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], true).await;
        t.upsert(&[row(4, 40, "b")], true).await;
        t.upsert(&[row(6, 60, "b")], true).await;
        let stale = t.handle.table().clone();

        compact_partition(&mut t, "b").await;

        let stats = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(5, 50, "c")])],
            schema(),
            t.opts(true),
        )
        .await
        .unwrap_or_else(|e| panic!("{c}: the commit must land on the new version: {e:?}"));
        assert_eq!((stats.rows_updated, stats.rows_inserted), (0, 1), "{c}");

        t.handle.refresh().await.unwrap();
        assert_eq!(
            t.rows().await,
            vec![
                row(1, 10, "a"),
                row(4, 40, "b"),
                row(5, 50, "c"),
                row(6, 60, "b")
            ],
            "{c}"
        );
    }
}

/// A compaction that lands first removed the file that holds the key this upsert moves,
/// so the planned Remove names a dead file and the upsert plans again.
#[tokio::test]
async fn a_concurrent_compaction_of_a_file_this_upsert_rewrites_conflicts() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], true).await;
        t.upsert(&[row(2, 20, "a")], true).await;
        let stale = t.handle.table().clone();

        compact_partition(&mut t, "a").await;

        let err = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(1, 11, "b")])],
            schema(),
            t.opts(true),
        )
        .await
        .expect_err("the planned rewrite removes a file the compaction removed");
        assert!(matches!(err, Error::Conflict(_)), "{c}: {err:?}");

        t.handle.refresh().await.unwrap();
        t.upsert(&[row(1, 11, "b")], true).await;
        assert_eq!(
            t.rows().await,
            vec![row(1, 11, "b"), row(2, 20, "a")],
            "{c}"
        );
    }
}

/// A plain append by another writer (delta-rs, no index entry) lands first with a key of
/// the batch in another partition, so the upsert plans again instead of duplicating it.
#[tokio::test]
async fn a_concurrent_append_of_a_batch_key_conflicts() {
    for (mode, cache) in configs() {
        let c = ctx(mode, cache);
        let mut t = Table::new(Layout::Partitioned, mode, cache).await;
        t.upsert(&[row(1, 10, "a")], true).await;
        let stale = t.handle.table().clone();

        t.write_foreign(&[row(5, 50, "b")]).await;

        let err = deltalite_core::upsert::upsert(
            &stale,
            vec![batch(&[row(5, 51, "c")])],
            schema(),
            t.opts(true),
        )
        .await
        .expect_err("a new file holds a key of the batch");
        assert!(matches!(err, Error::Conflict(_)), "{c}: {err:?}");

        t.upsert(&[row(5, 51, "c")], true).await;
        assert_eq!(
            t.rows().await,
            vec![row(1, 10, "a"), row(5, 51, "c")],
            "{c}"
        );
    }
}
