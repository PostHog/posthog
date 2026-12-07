//! The persisted PK index in upserts. Each case runs the same upserts against two copies
//! of one table, one with the index and one without, and requires the same rows and the
//! same file decisions; the index may only change which files are read.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::{Arc, LazyLock, Mutex};

use arrow_array::{Array, ArrayRef, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema, SchemaRef};
use deltalake::kernel::{DataType as KernelType, StructField};
use deltalake::logstore::{
    default_logstore, logstore_factories, object_store_factories, LogStore, LogStoreFactory,
    ObjectStoreFactory, StorageConfig,
};
use deltalake::operations::create::CreateBuilder;
use deltalake::writer::{DeltaWriter, RecordBatchWriter};
use deltalake::{DeltaResult, Path};
use deltalite_core::handle::TableHandle;
use deltalite_core::limits::ProcessLimits;
use deltalite_core::pkhash::{persisted_signature, KeyHasher};
use deltalite_core::pkindex::format::{Entry, EntryKind, Partition, SegmentBuilder};
use deltalite_core::pkindex::naming::{parse_data_file, segment_path, SegmentId};
use deltalite_core::pkindex::read::read_whole_segment;
use deltalite_core::pkindex::{PkIndexMode, INDEX_DIR};
use deltalite_core::table::MultipartConfig;
use deltalite_core::upsert::{UpsertOptions, UpsertStats};
use deltalite_core::ProbeCache;
use futures::stream::BoxStream;
use object_store::local::LocalFileSystem;
use object_store::{
    CopyOptions, GetOptions, GetResult, ListResult, MultipartUpload, ObjectMeta, ObjectStore,
    ObjectStoreExt, PutMultipartOptions, PutOptions, PutPayload, PutResult, RenameOptions,
};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;

// ---- a store that can fail the index's requests ------------------------------------

#[derive(Debug, Clone, Copy, Default)]
struct Fault {
    fail_index_puts: bool,
    fail_index_gets: bool,
}

/// Faults by table directory, so concurrent tests only fail their own tables.
static FAULTS: LazyLock<Mutex<Vec<(String, Fault)>>> = LazyLock::new(Default::default);

fn set_fault(dir: &std::path::Path, fault: Fault) {
    let prefix = Path::from(dir.to_string_lossy().as_ref()).to_string();
    let mut faults = FAULTS.lock().unwrap();
    faults.retain(|(p, _)| *p != prefix);
    faults.push((prefix, fault));
}

fn fault_for(location: &Path) -> Fault {
    if !location.as_ref().contains(INDEX_DIR) {
        return Fault::default();
    }
    FAULTS
        .lock()
        .unwrap()
        .iter()
        .find(|(prefix, _)| location.as_ref().starts_with(prefix.as_str()))
        .map(|(_, f)| *f)
        .unwrap_or_default()
}

fn injected() -> object_store::Error {
    object_store::Error::Generic {
        store: "pkfault",
        source: "injected failure".into(),
    }
}

#[derive(Debug)]
struct FaultStore {
    inner: Arc<dyn ObjectStore>,
}

impl std::fmt::Display for FaultStore {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "FaultStore({})", self.inner)
    }
}

#[async_trait::async_trait]
impl ObjectStore for FaultStore {
    async fn put_opts(
        &self,
        location: &Path,
        payload: PutPayload,
        opts: PutOptions,
    ) -> object_store::Result<PutResult> {
        if fault_for(location).fail_index_puts {
            return Err(injected());
        }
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
        if fault_for(location).fail_index_gets {
            return Err(injected());
        }
        self.inner.get_opts(location, options).await
    }

    fn delete_stream(
        &self,
        locations: BoxStream<'static, object_store::Result<Path>>,
    ) -> BoxStream<'static, object_store::Result<Path>> {
        self.inner.delete_stream(locations)
    }

    // Sorted: cloud stores list lexicographically and delta-kernel relies on it.
    fn list(&self, prefix: Option<&Path>) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
        sorted(self.inner.list(prefix))
    }

    fn list_with_offset(
        &self,
        prefix: Option<&Path>,
        offset: &Path,
    ) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
        sorted(self.inner.list_with_offset(prefix, offset))
    }

    async fn list_with_delimiter(&self, prefix: Option<&Path>) -> object_store::Result<ListResult> {
        self.inner.list_with_delimiter(prefix).await
    }

    async fn copy_opts(
        &self,
        from: &Path,
        to: &Path,
        options: CopyOptions,
    ) -> object_store::Result<()> {
        self.inner.copy_opts(from, to, options).await
    }

    async fn rename_opts(
        &self,
        from: &Path,
        to: &Path,
        options: RenameOptions,
    ) -> object_store::Result<()> {
        self.inner.rename_opts(from, to, options).await
    }
}

fn sorted(
    stream: BoxStream<'static, object_store::Result<ObjectMeta>>,
) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
    use futures::{StreamExt, TryStreamExt};
    futures::stream::once(async move {
        let mut items: Vec<ObjectMeta> = stream.try_collect().await?;
        items.sort_by(|a, b| a.location.cmp(&b.location));
        Ok::<_, object_store::Error>(futures::stream::iter(items.into_iter().map(Ok)))
    })
    .try_flatten()
    .boxed()
}

#[derive(Debug, Default)]
struct Factory;

impl ObjectStoreFactory for Factory {
    fn parse_url_opts(
        &self,
        url: &url::Url,
        _config: &StorageConfig,
    ) -> DeltaResult<(Arc<dyn ObjectStore>, Path)> {
        let store = FaultStore {
            inner: Arc::new(LocalFileSystem::new()),
        };
        Ok((Arc::new(store), Path::from_url_path(url.path())?))
    }
}

impl LogStoreFactory for Factory {
    fn with_options(
        &self,
        prefixed_store: Arc<dyn ObjectStore>,
        root_store: Arc<dyn ObjectStore>,
        location: &url::Url,
        options: &StorageConfig,
    ) -> DeltaResult<Arc<dyn LogStore>> {
        Ok(default_logstore(
            prefixed_store,
            root_store,
            location,
            options,
        ))
    }
}

fn register_scheme() {
    static ONCE: std::sync::Once = std::sync::Once::new();
    ONCE.call_once(|| {
        let scheme = url::Url::parse("pkfault://").expect("static url");
        object_store_factories().insert(scheme.clone(), Arc::new(Factory));
        logstore_factories().insert(scheme, Arc::new(Factory));
    });
}

// ---- tables and batches ------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Keys {
    Int,
    Str,
    Composite,
}

impl Keys {
    const ALL: [Keys; 3] = [Keys::Int, Keys::Str, Keys::Composite];

    fn primary_keys(self) -> Vec<String> {
        let names: &[&str] = match self {
            Keys::Int => &["id_i"],
            Keys::Str => &["id_s"],
            Keys::Composite => &["id_s", "id_i"],
        };
        names.iter().map(|s| s.to_string()).collect()
    }

    fn types(self) -> Vec<DataType> {
        self.primary_keys()
            .iter()
            .map(|k| match k.as_str() {
                "id_i" => DataType::Int64,
                _ => DataType::Utf8,
            })
            .collect()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Layout {
    Partitioned,
    Unpartitioned,
}

const LAYOUTS: [Layout; 2] = [Layout::Partitioned, Layout::Unpartitioned];

fn schema() -> SchemaRef {
    Arc::new(Schema::new(vec![
        Field::new("id_i", DataType::Int64, true),
        Field::new("id_s", DataType::Utf8, true),
        Field::new("v", DataType::Int64, true),
        Field::new("p", DataType::Utf8, true),
    ]))
}

/// Rows for keys `ks` (key `k` lives in partition `parts[k % parts.len()]`), plus
/// `null_rows` rows whose PK columns are NULL, which never match and always insert.
fn rows(ks: &[u64], v: i64, null_rows: usize, parts: &[String]) -> RecordBatch {
    let mut id_i: Vec<Option<i64>> = ks.iter().map(|k| Some(*k as i64)).collect();
    let mut id_s: Vec<Option<String>> = ks.iter().map(|k| Some(format!("k{k:06}"))).collect();
    let part = |k: u64| parts[(k % parts.len() as u64) as usize].clone();
    let mut p: Vec<String> = ks.iter().map(|k| part(*k)).collect();
    for i in 0..null_rows {
        id_i.push(None);
        id_s.push(None);
        p.push(part(i as u64));
    }
    let n = id_i.len();
    RecordBatch::try_new(
        schema(),
        vec![
            Arc::new(Int64Array::from(id_i)),
            Arc::new(StringArray::from(id_s)),
            Arc::new(Int64Array::from(vec![v; n])),
            Arc::new(StringArray::from(p)),
        ],
    )
    .unwrap()
}

fn default_parts() -> Vec<String> {
    (0..4).map(|p| p.to_string()).collect()
}

async fn create_table(dir: &std::path::Path, layout: Layout) -> deltalake::DeltaTable {
    register_scheme();
    let mut create = CreateBuilder::new()
        .with_location(dir.to_str().unwrap())
        .with_columns(vec![
            StructField::new("id_i", KernelType::LONG, true),
            StructField::new("id_s", KernelType::STRING, true),
            StructField::new("v", KernelType::LONG, true),
            StructField::new("p", KernelType::STRING, true),
        ]);
    if layout == Layout::Partitioned {
        create = create.with_partition_columns(vec!["p".to_string()]);
    }
    create.await.unwrap()
}

/// Create a table in `dir`; with `seed_keys`, write keys `3 * i` for `i < seed_keys` with
/// delta-rs's own writer (UUIDv4 names, no index) in `flushes` commits whose files each
/// span the key range, so other keys inside the range are inserts no stats can prune.
async fn create(
    dir: &std::path::Path,
    layout: Layout,
    parts: &[String],
    seed_keys: u64,
    flushes: u64,
) -> TableHandle {
    let mut table = create_table(dir, layout).await;
    for f in 0..flushes {
        let ks: Vec<u64> = (0..seed_keys)
            .filter(|i| (i / parts.len() as u64) % flushes == f)
            .map(|i| 3 * i)
            .collect();
        let mut w = RecordBatchWriter::for_table(&table).unwrap();
        w.write(rows(&ks, 0, 0, parts)).await.unwrap();
        w.flush_and_commit(&mut table).await.unwrap();
    }
    open(dir).await
}

/// A table partitioned by `p` whose partition "0" holds three files of delta-rs's own
/// writer (UUIDv4 names, no index). File `f` holds keys `2 * (3 * j + f)` for `j < 60`,
/// so every file spans the key range and an odd key is an insert no stats can prune.
async fn interleaved_legacy_files(dir: &std::path::Path) -> TableHandle {
    let mut table = create_table(dir, Layout::Partitioned).await;
    for f in 0..3 {
        let ks: Vec<u64> = (0..60).map(|j| 2 * (3 * j + f)).collect();
        let mut w = RecordBatchWriter::for_table(&table).unwrap();
        w.write(rows(&ks, 0, 0, &["0".to_string()])).await.unwrap();
        w.flush_and_commit(&mut table).await.unwrap();
    }
    open(dir).await
}

async fn open(dir: &std::path::Path) -> TableHandle {
    register_scheme();
    TableHandle::open(
        format!("pkfault://{}", dir.to_string_lossy()),
        HashMap::new(),
    )
    .await
    .unwrap()
}

type Row = (Option<i64>, Option<String>, i64, Option<String>);

async fn read_file(handle: &TableHandle, path: &str) -> Vec<RecordBatch> {
    let bytes = handle
        .table()
        .object_store()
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

fn column(batch: &RecordBatch, name: &str, ty: &DataType) -> ArrayRef {
    let c = batch.column(batch.schema().index_of(name).unwrap());
    arrow_cast::cast(c, ty).unwrap()
}

/// Every live row as (id_i, id_s, v, p), sorted.
async fn read_rows(handle: &TableHandle) -> Vec<Row> {
    let mut out = Vec::new();
    for f in handle.files().unwrap() {
        for batch in read_file(handle, &f.path).await {
            let id_i = column(&batch, "id_i", &DataType::Int64);
            let id_i = id_i.as_any().downcast_ref::<Int64Array>().unwrap();
            let id_s = column(&batch, "id_s", &DataType::Utf8);
            let id_s = id_s.as_any().downcast_ref::<StringArray>().unwrap();
            let v = column(&batch, "v", &DataType::Int64);
            let v = v.as_any().downcast_ref::<Int64Array>().unwrap();
            let stored_p = batch
                .schema()
                .index_of("p")
                .ok()
                .map(|_| column(&batch, "p", &DataType::Utf8));
            for i in 0..batch.num_rows() {
                let p = match &stored_p {
                    Some(p) => {
                        let p = p.as_any().downcast_ref::<StringArray>().unwrap();
                        (!p.is_null(i)).then(|| p.value(i).to_string())
                    }
                    None => f.partition_values.get("p").cloned().flatten(),
                };
                out.push((
                    (!id_i.is_null(i)).then(|| id_i.value(i)),
                    (!id_s.is_null(i)).then(|| id_s.value(i).to_string()),
                    v.value(i),
                    p,
                ));
            }
        }
    }
    out.sort();
    out
}

/// Deterministic pseudo-random sequence, so both copies get the same batches.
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

fn opts(keys: Keys, mode: PkIndexMode, round: u64) -> UpsertOptions {
    UpsertOptions {
        primary_keys: keys.primary_keys(),
        limits: Arc::new(ProcessLimits::with_fetch(8, 16, 256 << 20, 256 << 20)),
        // Small files, so one upsert writes several files per partition.
        target_file_size: Some(2 * 1024),
        isolate_source_rows: round % 3 == 1,
        // One reader per partition makes the output layout deterministic, so the two
        // copies can be compared file decision by file decision.
        max_parallel_files: 1,
        probe_cache: None,
        pk_index: mode,
        ..Default::default()
    }
}

/// The file decisions of an upsert, which the index must not change.
fn decisions(s: &UpsertStats) -> [usize; 7] {
    [
        s.files_removed,
        s.files_added,
        s.files_carried_over,
        s.rows_updated,
        s.rows_inserted,
        s.rows_copied,
        s.null_pk_rows,
    ]
}

/// One table under test: a copy with the index and a copy without it.
struct Twin {
    indexed: TableHandle,
    plain: TableHandle,
    keys: Keys,
    parts: Vec<String>,
    last_keys: Vec<u64>,
    next_new_key: u64,
    dirs: (tempfile::TempDir, tempfile::TempDir),
}

impl Twin {
    async fn new(layout: Layout, keys: Keys, parts: Vec<String>, seed_keys: u64) -> Self {
        let (a, b) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let flushes = if seed_keys == 0 { 0 } else { 4 };
        Self {
            indexed: create(a.path(), layout, &parts, seed_keys, flushes).await,
            plain: create(b.path(), layout, &parts, seed_keys, flushes).await,
            keys,
            parts,
            last_keys: Vec::new(),
            next_new_key: 3 * seed_keys,
            dirs: (a, b),
        }
    }

    fn dir(&self) -> &std::path::Path {
        self.dirs.0.path()
    }

    /// Updates of keys the last upsert wrote, updates of older keys, and new keys.
    fn batch_keys(&mut self, rng: &mut Lcg) -> Vec<u64> {
        let mut ks: Vec<u64> = Vec::new();
        ks.extend(self.last_keys.iter().take(10));
        ks.extend((0..20).map(|_| rng.next(self.next_new_key)));
        ks.extend(self.next_new_key..self.next_new_key + 15);
        self.next_new_key += 15;
        ks.sort_unstable();
        ks.dedup();
        self.last_keys = ks.clone();
        ks
    }

    /// Upsert `ks` into both copies and require the same rows and decisions.
    async fn upsert_keys(
        &mut self,
        ks: &[u64],
        mode: PkIndexMode,
        round: u64,
        cache: Option<Arc<ProbeCache>>,
    ) -> (UpsertStats, UpsertStats) {
        let batch = rows(ks, round as i64 + 1, (round % 2) as usize * 2, &self.parts);
        let mut indexed_opts = opts(self.keys, mode, round);
        indexed_opts.probe_cache = cache;
        let with = self
            .indexed
            .upsert(
                vec![batch.clone()],
                schema(),
                indexed_opts,
                MultipartConfig::default(),
            )
            .await
            .unwrap();
        let without = self
            .plain
            .upsert(
                vec![batch],
                schema(),
                opts(self.keys, PkIndexMode::Off, round),
                MultipartConfig::default(),
            )
            .await
            .unwrap();
        let ctx = format!("{:?} {mode} round {round}", self.keys);
        assert_eq!(
            decisions(&with),
            decisions(&without),
            "{ctx}: {with:?} vs {without:?}"
        );
        assert_eq!(
            read_rows(&self.indexed).await,
            read_rows(&self.plain).await,
            "{ctx}"
        );
        (with, without)
    }

    async fn round(
        &mut self,
        rng: &mut Lcg,
        mode: PkIndexMode,
        round: u64,
    ) -> (UpsertStats, UpsertStats) {
        let ks = self.batch_keys(rng);
        self.upsert_keys(&ks, mode, round, None).await
    }
}

/// Every live file of `handle` written with the index has a valid entry: same size and
/// row count, and exactly the scheme-1 hashes of the PK values read back from the file.
async fn check_entries(handle: &TableHandle, keys: Keys, layout: Layout) -> usize {
    let pks = keys.primary_keys();
    let types = keys.types();
    let pcol = (layout == Layout::Partitioned).then_some("p");
    let signature = persisted_signature(&pks, &types, pcol).unwrap();
    let hasher = KeyHasher::new(&types).unwrap();
    let store = handle.table().object_store();
    let mut checked = 0;
    for f in handle.files().unwrap() {
        let (segment, _) = parse_data_file(&f.path)
            .unwrap_or_else(|| panic!("{} is not named after a segment", f.path));
        let read = read_whole_segment(&store, segment, signature)
            .await
            .unwrap_or_else(|e| panic!("segment of {}: {e}", f.path));
        let want_partition = match pcol {
            None => Partition::Unpartitioned,
            Some(_) => match f.partition_values.get("p").cloned().flatten() {
                Some(v) if !v.is_empty() => Partition::Value(v),
                _ => Partition::Null,
            },
        };
        let entry = read
            .blocks
            .iter()
            .filter(|b| b.partition == want_partition)
            .flat_map(|b| &b.entries)
            .find(|e| e.path == f.path)
            .unwrap_or_else(|| panic!("no entry for {}", f.path));
        let mut hashes = Vec::new();
        let mut file_rows = 0u64;
        for batch in read_file(handle, &f.path).await {
            let cols: Vec<ArrayRef> = pks
                .iter()
                .zip(&types)
                .map(|(k, t)| column(&batch, k, t))
                .collect();
            hasher
                .hash_columns(&cols, batch.num_rows(), &mut hashes)
                .unwrap();
            file_rows += batch.num_rows() as u64;
        }
        hashes.sort_unstable();
        hashes.dedup();
        assert_eq!(entry.hashes, hashes, "{}", f.path);
        assert_eq!(entry.num_rows, file_rows, "{}", f.path);
        assert_eq!(entry.file_size, f.size as u64, "{}", f.path);
        checked += 1;
    }
    checked
}

fn segment_files(dir: &std::path::Path) -> Vec<std::path::PathBuf> {
    let Ok(entries) = std::fs::read_dir(dir.join(INDEX_DIR).join("v1")) else {
        return Vec::new();
    };
    entries.map(|e| e.unwrap().path()).collect()
}

// ---- 1. Off mode ---------------------------------------------------------------------

#[tokio::test]
async fn off_mode_names_files_as_before_and_writes_no_index() {
    assert_eq!(UpsertOptions::default().pk_index, PkIndexMode::Off);
    for layout in LAYOUTS {
        let mut twin = Twin::new(layout, Keys::Composite, default_parts(), 200).await;
        let cache = Arc::new(ProbeCache::new(64 << 20));
        let mut rng = Lcg(7);
        for round in 0..4 {
            let ks = twin.batch_keys(&mut rng);
            // The cached Off run must decide exactly as the uncached one, as before.
            let (with, _) = twin
                .upsert_keys(&ks, PkIndexMode::Off, round, Some(cache.clone()))
                .await;
            assert_eq!(with.files_index_hit + with.files_index_skipped, 0);
            assert_eq!(with.files_index_unknown + with.pk_index_segments_read, 0);
            assert_eq!(
                with.pk_index_entries_written + with.pk_index_learned_entries,
                0
            );
            assert!(with.pk_index_fallbacks.is_empty());
            assert!(!with.pk_index_write_failed);
        }
        for handle in [&twin.indexed, &twin.plain] {
            for f in handle.files().unwrap() {
                assert_eq!(parse_data_file(&f.path), None, "{}", f.path);
                let name = f.path.rsplit('/').next().unwrap();
                let id = uuid::Uuid::parse_str(&name[11..47]).unwrap();
                assert_eq!(id.get_version_num(), 4, "{}", f.path);
            }
        }
        assert!(!twin.dir().join(INDEX_DIR).exists(), "{layout:?}");
    }
}

// ---- 2. Write mode ---------------------------------------------------------------------

#[tokio::test]
async fn write_mode_names_files_after_their_segment_and_records_their_keys() {
    for layout in LAYOUTS {
        for keys in Keys::ALL {
            let mut twin = Twin::new(layout, keys, default_parts(), 0).await;
            let mut rng = Lcg(11);
            let mut probed = 0;
            for round in 0..4 {
                let (with, _) = twin.round(&mut rng, PkIndexMode::Write, round).await;
                assert_eq!(with.pk_index_entries_written, with.files_added, "{keys:?}");
                assert!(with.pk_index_segment_bytes > 0);
                assert_eq!(with.files_index_hit + with.files_index_skipped, 0);
                assert_eq!(with.pk_index_segments_read, 0, "Write mode reads nothing");
                probed += with.files_probed;
                let checked = check_entries(&twin.indexed, keys, layout).await;
                assert_eq!(checked, twin.indexed.files().unwrap().len());
            }
            assert!(probed > 0, "{layout:?} {keys:?}");
            assert_eq!(segment_files(twin.dir()).len(), 4, "one segment per upsert");
        }
    }
}

// ---- 3 and 7. On and Shadow over a sequence ------------------------------------------

async fn sequence(mode: PkIndexMode) {
    for layout in LAYOUTS {
        for keys in Keys::ALL {
            let mut twin = Twin::new(layout, keys, default_parts(), 0).await;
            let mut rng = Lcg(3);
            let (mut probed_plain, mut probed_indexed, mut decided) = (0, 0, 0);
            for round in 0..10 {
                let (with, without) = twin.round(&mut rng, mode, round).await;
                let ctx = format!("{layout:?} {keys:?} {mode} round {round}");
                assert_eq!(with.files_index_unknown, 0, "{ctx}: {with:?}");
                assert_eq!(with.pk_index_shadow_false_negatives, 0, "{ctx}");
                assert_eq!(with.pk_index_shadow_false_positives, 0, "{ctx}");
                assert!(!with.pk_index_write_failed, "{ctx}");
                if mode == PkIndexMode::On {
                    // Every file was written with an entry: no PK column is read.
                    assert_eq!(with.files_probed, 0, "{ctx}: {with:?}");
                } else {
                    assert_eq!(with.files_probed, without.files_probed, "{ctx}");
                }
                probed_plain += without.files_probed;
                probed_indexed += with.files_probed;
                decided += with.files_index_hit + with.files_index_skipped;
            }
            assert!(probed_plain > 0, "{layout:?} {keys:?}");
            assert!(decided > 0, "{layout:?} {keys:?}");
            if mode == PkIndexMode::On {
                assert_eq!(probed_indexed, 0);
            }
        }
    }
}

#[tokio::test]
async fn on_mode_matches_off_mode_and_reads_no_pk_column_of_an_indexed_table() {
    sequence(PkIndexMode::On).await;
}

#[tokio::test]
async fn shadow_mode_matches_off_mode_with_no_disagreement() {
    sequence(PkIndexMode::Shadow).await;
}

// ---- 4. learned entries --------------------------------------------------------------

#[tokio::test]
async fn files_of_another_writer_are_learned_then_not_probed_again() {
    for layout in LAYOUTS {
        for keys in [Keys::Str, Keys::Int] {
            let mut twin = Twin::new(layout, keys, default_parts(), 400).await;
            let legacy = twin.indexed.files().unwrap().len();
            // Inserts inside the seeded key range only: every file is a candidate, none
            // holds a key, so every probed file is learned.
            let ks: Vec<u64> = (0..400).step_by(7).map(|i| 3 * i + 1).collect();
            let (first, _) = twin.upsert_keys(&ks, PkIndexMode::On, 0, None).await;
            assert!(first.files_probed > 0, "{layout:?} {keys:?}");
            assert_eq!(first.files_index_unknown, first.files_probed);
            assert_eq!(
                first.pk_index_fallbacks.get("unnamed"),
                Some(&first.files_probed)
            );
            assert_eq!(first.pk_index_learned_entries, first.files_probed);
            assert_eq!(first.pk_index_learned_entries, legacy);

            // Updates of seeded keys and inserts: the learned entries decide every
            // legacy file, the written entries every new one.
            let ks: Vec<u64> = (0..400)
                .step_by(37)
                .flat_map(|i| [3 * i, 3 * i + 2])
                .collect();
            let (second, without) = twin.upsert_keys(&ks, PkIndexMode::On, 1, None).await;
            assert_eq!(second.files_probed, 0, "{layout:?} {keys:?}: {second:?}");
            assert_eq!(second.files_index_unknown, 0);
            assert!(second.files_index_hit > 0);
            assert!(without.files_probed > 0);
        }
    }
}

/// One cold upsert (no probe cache) of `ks` into partition "0", with one output file.
async fn upsert_cold(
    handle: &mut TableHandle,
    ks: &[u64],
    v: i64,
    mode: PkIndexMode,
    across: bool,
) -> UpsertStats {
    let opts = UpsertOptions {
        primary_keys: Keys::Int.primary_keys(),
        limits: Arc::new(ProcessLimits::with_fetch(8, 16, 256 << 20, 256 << 20)),
        probe_cache: None,
        pk_index: mode,
        match_across_partitions: across,
        ..Default::default()
    };
    handle
        .upsert(
            vec![rows(ks, v, 0, &["0".to_string()])],
            schema(),
            opts,
            MultipartConfig::default(),
        )
        .await
        .unwrap()
}

/// The segments the live files of `handle` name.
fn live_segments(handle: &TableHandle) -> BTreeSet<SegmentId> {
    handle
        .files()
        .unwrap()
        .iter()
        .filter_map(|f| parse_data_file(&f.path).map(|(s, _)| s))
        .collect()
}

/// The learned entries of `segment`, by path.
async fn learned_entries(
    handle: &TableHandle,
    segment: SegmentId,
) -> BTreeMap<String, (Partition, Entry)> {
    let signature =
        persisted_signature(&Keys::Int.primary_keys(), &Keys::Int.types(), Some("p")).unwrap();
    let read = read_whole_segment(&handle.table().object_store(), segment, signature)
        .await
        .unwrap();
    read.blocks
        .into_iter()
        .flat_map(|b| {
            let partition = b.partition;
            b.entries
                .into_iter()
                .filter(|e| e.kind == EntryKind::Learned)
                .map(move |e| (e.path.clone(), (partition.clone(), e)))
        })
        .collect()
}

#[tokio::test]
async fn learned_entries_move_with_the_last_file_that_names_their_segment() {
    for mode in [PkIndexMode::Shadow, PkIndexMode::On] {
        for across in [false, true] {
            let ctx = format!("{mode} across={across}");
            let dir = tempfile::tempdir().unwrap();
            let mut handle = interleaved_legacy_files(dir.path()).await;

            // File 0 is rewritten into segment S1, which learns files 1 and 2.
            let first = upsert_cold(&mut handle, &[150], 1, mode, across).await;
            assert_eq!(first.files_index_unknown, 3, "{ctx}: {first:?}");
            assert_eq!(first.pk_index_learned_entries, 2, "{ctx}");
            let s1 = live_segments(&handle);
            assert_eq!(s1.len(), 1, "{ctx}");
            let s1 = *s1.first().unwrap();

            // S1 decides files 1 and 2, and its only file is rewritten into S2: the
            // upsert copies the two entries into S2, exactly as S1 holds them.
            let second = upsert_cold(&mut handle, &[156], 2, mode, across).await;
            assert_eq!(
                (
                    second.files_index_hit,
                    second.files_index_skipped,
                    second.files_index_unknown
                ),
                (1, 2, 0),
                "{ctx}: {second:?}"
            );
            assert_eq!(second.files_removed, 1, "{ctx}");
            assert_eq!(second.pk_index_learned_entries, 2, "{ctx}: {second:?}");
            let s2 = live_segments(&handle);
            assert_eq!(s2.len(), 1, "{ctx}");
            let s2 = *s2.first().unwrap();
            assert_ne!(s1, s2, "{ctx}");
            let (old, new) = (
                learned_entries(&handle, s1).await,
                learned_entries(&handle, s2).await,
            );
            assert_eq!(old.len(), 2, "{ctx}");
            assert_eq!(new, old, "{ctx}");

            // No live file names S1 any more; S2 decides every file.
            let third = upsert_cold(&mut handle, &[151], 3, mode, across).await;
            assert_eq!(
                third.files_index_unknown, 0,
                "{ctx}: {:?}",
                third.pk_index_fallbacks
            );
            assert_eq!(third.files_index_skipped, 3, "{ctx}: {third:?}");
            assert_eq!(third.pk_index_learned_entries, 0, "{ctx}");
            assert_eq!(third.pk_index_shadow_false_negatives, 0, "{ctx}");
            if mode == PkIndexMode::On {
                assert_eq!(third.files_probed, 0, "{ctx}: {third:?}");
            }
        }
    }
}

#[tokio::test]
async fn learned_entries_stay_in_a_segment_that_keeps_a_live_name() {
    for mode in [PkIndexMode::Shadow, PkIndexMode::On] {
        for across in [false, true] {
            let ctx = format!("{mode} across={across}");
            let dir = tempfile::tempdir().unwrap();
            let mut handle = interleaved_legacy_files(dir.path()).await;
            let first = upsert_cold(&mut handle, &[150], 1, mode, across).await;
            assert_eq!(first.pk_index_learned_entries, 2, "{ctx}");

            // Updates a key of legacy file 1: file 1 is removed, the S1 file stays live,
            // so file 2's entry stays reachable in S1 and nothing is copied.
            let second = upsert_cold(&mut handle, &[152], 2, mode, across).await;
            assert_eq!(
                (
                    second.files_index_hit,
                    second.files_index_skipped,
                    second.files_index_unknown
                ),
                (1, 2, 0),
                "{ctx}: {second:?}"
            );
            assert_eq!(second.files_removed, 1, "{ctx}");
            assert_eq!(second.pk_index_learned_entries, 0, "{ctx}: {second:?}");
            assert_eq!(live_segments(&handle).len(), 2, "{ctx}");

            // An insert: S1 still decides file 2, S2 its own file.
            let third = upsert_cold(&mut handle, &[151], 3, mode, across).await;
            assert_eq!(third.files_index_unknown, 0, "{ctx}: {third:?}");
            assert_eq!(third.pk_index_learned_entries, 0, "{ctx}: {third:?}");
        }
    }
}

/// Rewrites the segment that `path` names without `path`'s entry, as a writer that
/// dropped the entry would have written it.
async fn drop_entry(handle: &TableHandle, dir: &std::path::Path, path: &str) {
    let signature =
        persisted_signature(&Keys::Int.primary_keys(), &Keys::Int.types(), Some("p")).unwrap();
    let (segment, _) = parse_data_file(path).unwrap();
    let read = read_whole_segment(&handle.table().object_store(), segment, signature)
        .await
        .unwrap();
    let mut b = SegmentBuilder::new(segment, signature);
    for block in read.blocks {
        for e in block.entries.into_iter().filter(|e| e.path != path) {
            assert!(b.add(block.partition.clone(), e));
        }
    }
    std::fs::write(dir.join(segment_path(segment).as_ref()), b.finish(0)).unwrap();
}

#[tokio::test]
async fn a_named_file_without_an_entry_in_its_segment_is_learned_once() {
    for mode in [PkIndexMode::Shadow, PkIndexMode::On] {
        for across in [false, true] {
            let ctx = format!("{mode} across={across}");
            let dir = tempfile::tempdir().unwrap();
            create_table(dir.path(), Layout::Partitioned).await;
            let mut handle = open(dir.path()).await;
            let ks: Vec<u64> = (0..50).map(|k| 4 * k).collect();
            upsert_cold(&mut handle, &ks, 0, mode, across).await;
            let files = handle.files().unwrap();
            assert_eq!(files.len(), 1, "{ctx}");
            let f = files[0].path.clone();
            drop_entry(&handle, dir.path(), &f).await;

            // An insert inside f's key range: f names its segment, which has no entry
            // for it, so f is probed and learned into the new segment.
            let first = upsert_cold(&mut handle, &[1], 1, mode, across).await;
            assert_eq!(first.files_index_unknown, 1, "{ctx}: {first:?}");
            assert_eq!(first.pk_index_fallbacks.get("no_entry"), Some(&1), "{ctx}");
            assert_eq!(first.pk_index_learned_entries, 1, "{ctx}");
            let segments = live_segments(&handle);
            assert_eq!(segments.len(), 2, "{ctx}");
            let (learner, _) = parse_data_file(
                &handle
                    .files()
                    .unwrap()
                    .into_iter()
                    .find(|x| x.path != f)
                    .unwrap()
                    .path,
            )
            .unwrap();
            let learned = learned_entries(&handle, learner).await;
            assert_eq!(learned.keys().collect::<Vec<_>>(), vec![&f], "{ctx}");

            // Another insert, which stats keep away from the new file: f is decided by
            // its learned entry in the other live segment, and not learned again.
            let second = upsert_cold(&mut handle, &[3], 2, mode, across).await;
            assert_eq!(second.files_index_unknown, 0, "{ctx}: {second:?}");
            assert_eq!(second.files_index_skipped, 1, "{ctx}: {second:?}");
            assert_eq!(second.pk_index_learned_entries, 0, "{ctx}: {second:?}");
            assert_eq!(second.pk_index_segments_read, 2, "{ctx}: {second:?}");
            assert_eq!(second.pk_index_shadow_false_negatives, 0, "{ctx}");
            if mode == PkIndexMode::On {
                assert_eq!(second.files_probed, 0, "{ctx}: {second:?}");
            }
            assert_eq!(read_rows(&handle).await.len(), 52, "{ctx}");
        }
    }
}

// ---- 5. fallbacks ------------------------------------------------------------------------

#[derive(Debug, Clone, Copy)]
enum Damage {
    Delete,
    CorruptByte,
    Truncate,
    FailGets,
}

#[tokio::test]
async fn a_damaged_or_unreadable_index_only_costs_probes() {
    for damage in [
        Damage::Delete,
        Damage::CorruptByte,
        Damage::Truncate,
        Damage::FailGets,
    ] {
        let mut twin = Twin::new(Layout::Partitioned, Keys::Str, default_parts(), 0).await;
        let mut rng = Lcg(5);
        twin.round(&mut rng, PkIndexMode::On, 0).await;
        for path in segment_files(twin.dir()) {
            match damage {
                Damage::Delete => std::fs::remove_file(&path).unwrap(),
                Damage::CorruptByte => {
                    let mut bytes = std::fs::read(&path).unwrap();
                    let at = bytes.len() / 2;
                    bytes[at] ^= 0x40;
                    std::fs::write(&path, bytes).unwrap();
                }
                Damage::Truncate => {
                    let bytes = std::fs::read(&path).unwrap();
                    std::fs::write(&path, &bytes[..bytes.len() / 2]).unwrap();
                }
                Damage::FailGets => {}
            }
        }
        if let Damage::FailGets = damage {
            set_fault(
                twin.dir(),
                Fault {
                    fail_index_gets: true,
                    ..Default::default()
                },
            );
        }
        let (with, _) = twin.round(&mut rng, PkIndexMode::On, 1).await;
        assert!(with.files_index_unknown > 0, "{damage:?}: {with:?}");
        assert_eq!(with.files_probed, with.files_index_unknown, "{damage:?}");
        let reasons: BTreeSet<&str> = with.pk_index_fallbacks.keys().copied().collect();
        match damage {
            Damage::Delete => assert!(reasons.contains("missing"), "{reasons:?}"),
            Damage::FailGets => assert!(reasons.contains("io"), "{reasons:?}"),
            Damage::CorruptByte | Damage::Truncate => {
                assert!(!reasons.contains("missing") && !reasons.contains("io"));
                assert!(!reasons.is_empty());
            }
        }
        // The next upsert still works and is still right.
        twin.round(&mut rng, PkIndexMode::On, 2).await;
    }
}

#[tokio::test]
async fn a_failed_segment_put_never_fails_the_upsert() {
    let mut twin = Twin::new(Layout::Partitioned, Keys::Composite, default_parts(), 0).await;
    set_fault(
        twin.dir(),
        Fault {
            fail_index_puts: true,
            ..Default::default()
        },
    );
    let mut rng = Lcg(9);
    let (first, _) = twin.round(&mut rng, PkIndexMode::On, 0).await;
    assert!(first.pk_index_write_failed);
    assert_eq!(first.pk_index_segment_bytes, 0);
    assert!(segment_files(twin.dir()).is_empty());
    let (second, _) = twin.round(&mut rng, PkIndexMode::On, 1).await;
    assert!(second.pk_index_write_failed);
    assert!(second.files_index_unknown > 0);
    assert_eq!(
        second.pk_index_fallbacks.get("missing"),
        Some(&second.files_index_unknown)
    );

    // Once PUTs work again, the files this upsert writes are indexed.
    set_fault(twin.dir(), Fault::default());
    let (third, _) = twin.round(&mut rng, PkIndexMode::On, 2).await;
    assert!(!third.pk_index_write_failed);
    assert!(third.pk_index_entries_written > 0);
}

// ---- 6. validation guards --------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Forgery {
    WrongSize,
    WrongRows,
    /// Right path, size and row count, but the hash of a key the file holds is missing.
    MissingHash,
}

#[tokio::test]
async fn forged_entries_are_refused_where_a_guard_applies_and_shadow_catches_the_rest() {
    for forgery in [Forgery::WrongSize, Forgery::WrongRows, Forgery::MissingHash] {
        let mut twin = Twin::new(Layout::Partitioned, Keys::Str, default_parts(), 0).await;
        let mut rng = Lcg(13);
        twin.round(&mut rng, PkIndexMode::On, 0).await;

        // A live file with an entry, and one key it holds.
        let f = twin.indexed.files().unwrap().into_iter().next().unwrap();
        let batch = read_file(&twin.indexed, &f.path).await.remove(0);
        let ids = column(&batch, "id_s", &DataType::Utf8);
        let ids = ids.as_any().downcast_ref::<StringArray>().unwrap();
        let i = (0..ids.len()).find(|i| !ids.is_null(*i)).unwrap();
        let key: u64 = ids.value(i)[1..].parse().unwrap();

        let pks = Keys::Str.primary_keys();
        let signature = persisted_signature(&pks, &Keys::Str.types(), Some("p")).unwrap();
        let (segment, _) = parse_data_file(&f.path).unwrap();
        let store = twin.indexed.table().object_store();
        let read = read_whole_segment(&store, segment, signature)
            .await
            .unwrap();
        let key_col: ArrayRef = Arc::new(StringArray::from(vec![format!("k{key:06}")]));
        let key_hash = KeyHasher::new(&Keys::Str.types())
            .unwrap()
            .hash_rows(&[key_col], 1)
            .unwrap()[0]
            .unwrap();
        let mut b = SegmentBuilder::new(segment, signature);
        for block in read.blocks {
            for mut e in block.entries {
                if e.path == f.path {
                    match forgery {
                        Forgery::WrongSize => e.file_size += 1,
                        Forgery::WrongRows => e.num_rows += 1,
                        Forgery::MissingHash => e.hashes.retain(|h| *h != key_hash),
                    }
                }
                assert!(b.add(block.partition.clone(), e));
            }
        }
        let local = twin.dir().join(segment_path(segment).as_ref());
        std::fs::write(&local, b.finish(0)).unwrap();

        let mode = match forgery {
            // This entry passes every guard, so mode On would carry the file over and
            // leave the old row beside the new one. Only Shadow mode, which still probes
            // what the index decided, can see it; that is why Shadow exists.
            Forgery::MissingHash => PkIndexMode::Shadow,
            _ => PkIndexMode::On,
        };
        let (with, _) = twin.upsert_keys(&[key], mode, 1, None).await;
        match forgery {
            Forgery::WrongSize => assert_eq!(with.pk_index_fallbacks.get("size"), Some(&1)),
            Forgery::WrongRows => {
                assert_eq!(with.pk_index_fallbacks.get("row_count"), Some(&1))
            }
            Forgery::MissingHash => {
                assert_eq!(with.pk_index_shadow_false_negatives, 1, "{with:?}");
                assert_eq!(with.pk_index_shadow_false_positives, 0);
            }
        }
        assert_eq!(with.rows_updated, 1, "{forgery:?}");
    }
}

// ---- 8. signature change ---------------------------------------------------------------

#[tokio::test]
async fn a_different_key_signature_ignores_the_index() {
    let mut twin = Twin::new(Layout::Partitioned, Keys::Str, default_parts(), 0).await;
    let mut rng = Lcg(17);
    twin.round(&mut rng, PkIndexMode::On, 0).await;
    twin.round(&mut rng, PkIndexMode::On, 1).await;
    twin.keys = Keys::Composite;
    let (with, _) = twin.round(&mut rng, PkIndexMode::On, 2).await;
    assert_eq!(
        with.files_index_hit + with.files_index_skipped,
        0,
        "{with:?}"
    );
    assert!(with.files_index_unknown > 0);
    assert_eq!(
        with.pk_index_fallbacks.get("signature"),
        Some(&with.files_index_unknown)
    );
    // The files this upsert wrote carry the new signature.
    let (next, _) = twin.round(&mut rng, PkIndexMode::On, 3).await;
    assert!(next.files_index_hit + next.files_index_skipped > 0);
}

// ---- 9. partition values that need encoding ------------------------------------------------

#[tokio::test]
async fn partition_values_that_need_encoding_are_indexed() {
    let parts: Vec<String> = ["a/b", "x=y", "100%", " sp ace", "ünï", ""]
        .iter()
        .map(|s| s.to_string())
        .collect();
    for keys in [Keys::Str, Keys::Int] {
        let mut twin = Twin::new(Layout::Partitioned, keys, parts.clone(), 0).await;
        let mut rng = Lcg(19);
        for round in 0..4 {
            let (with, _) = twin.round(&mut rng, PkIndexMode::On, round).await;
            assert_eq!(
                with.files_index_unknown, 0,
                "{keys:?} round {round}: {with:?}"
            );
            assert_eq!(with.files_probed, 0);
        }
        check_entries(&twin.indexed, keys, Layout::Partitioned).await;
        let values: BTreeSet<Option<String>> = twin
            .indexed
            .files()
            .unwrap()
            .into_iter()
            .map(|f| f.partition_values["p"].clone())
            .collect();
        // The empty value is the NULL partition, whichever way the log spells it.
        assert!(
            values.contains(&None) || values.contains(&Some(String::new())),
            "{values:?}"
        );
    }
}

// ---- 10. concurrent upserts ------------------------------------------------------------

#[tokio::test]
async fn concurrent_upserts_leave_every_live_file_indexed() {
    let keys = Keys::Composite;
    let parts = default_parts();
    let (dir, plain_dir) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
    let mut a = create(dir.path(), Layout::Partitioned, &parts, 0, 0).await;
    let mut b = open(dir.path()).await;
    let mut plain = create(plain_dir.path(), Layout::Partitioned, &parts, 0, 0).await;

    // Disjoint partitions, then the same partitions with disjoint keys.
    let rounds: Vec<(Vec<u64>, Vec<u64>)> = vec![
        (
            (0..80).filter(|k| k % 4 < 2).collect(),
            (0..80).filter(|k| k % 4 >= 2).collect(),
        ),
        ((0..80).step_by(3).collect(), (100..180).collect()),
        ((1..80).step_by(3).collect(), (0..80).step_by(5).collect()),
    ];
    for (round, (ka, kb)) in rounds.into_iter().enumerate() {
        let r = round as u64;
        let (ba, bb) = (
            rows(&ka, 10 + r as i64, 0, &parts),
            rows(&kb, 20 + r as i64, 0, &parts),
        );
        let (ra, rb) = tokio::join!(
            a.upsert(
                vec![ba.clone()],
                schema(),
                opts(keys, PkIndexMode::On, r),
                MultipartConfig::default()
            ),
            b.upsert(
                vec![bb.clone()],
                schema(),
                opts(keys, PkIndexMode::On, r),
                MultipartConfig::default()
            ),
        );
        ra.unwrap();
        rb.unwrap();
        // Overlapping keys get the value of whichever commit landed last; the plain
        // copy applies the batches in that order.
        let fresh = open(dir.path()).await;
        let rows_now = read_rows(&fresh).await;
        let order_b_last = kb.iter().find(|k| ka.contains(k)).is_none_or(|k| {
            rows_now
                .iter()
                .find(|row| row.0 == Some(*k as i64))
                .is_some_and(|row| row.2 == 20 + r as i64)
        });
        let order = if order_b_last { [ba, bb] } else { [bb, ba] };
        for batch in order {
            plain
                .upsert(
                    vec![batch],
                    schema(),
                    opts(keys, PkIndexMode::Off, r),
                    MultipartConfig::default(),
                )
                .await
                .unwrap();
        }
        assert_eq!(
            read_rows(&fresh).await,
            read_rows(&plain).await,
            "round {round}"
        );
        check_entries(&fresh, keys, Layout::Partitioned).await;
    }

    // Segments that no live file names are leftovers of attempts that lost a conflict;
    // every live file's segment exists.
    let fresh = open(dir.path()).await;
    let live: BTreeSet<SegmentId> = fresh
        .files()
        .unwrap()
        .iter()
        .map(|f| parse_data_file(&f.path).unwrap().0)
        .collect();
    let listed: BTreeSet<SegmentId> = segment_files(dir.path())
        .iter()
        .map(|p| {
            let name = p.file_name().unwrap().to_str().unwrap();
            SegmentId::from_hex(name.strip_suffix(".dpki").unwrap()).unwrap()
        })
        .collect();
    assert!(live.is_subset(&listed), "{live:?} {listed:?}");

    // And a later upsert decides every file from the index.
    let mut c = open(dir.path()).await;
    let ks: Vec<u64> = (0..200).step_by(7).collect();
    let stats = c
        .upsert(
            vec![rows(&ks, 99, 0, &parts)],
            schema(),
            opts(keys, PkIndexMode::On, 9),
            MultipartConfig::default(),
        )
        .await
        .unwrap();
    assert_eq!(stats.files_index_unknown, 0, "{stats:?}");
    assert_eq!(stats.files_probed, 0);
}

// ---- index-derived probe-cache entries ----------------------------------------------

/// Entries the index decided go into the probe cache only for mode `On`: a `Shadow` or
/// `Off` call that shares the cache must still read those files, or a bad entry would
/// skip its probe there too.
#[tokio::test]
async fn index_derived_cache_entries_are_seen_only_by_on_mode() {
    let absent =
        |offset: u64| -> Vec<u64> { (0..300).step_by(11).map(|i| 3 * i + offset).collect() };
    for layout in LAYOUTS {
        for mode in [PkIndexMode::Shadow, PkIndexMode::Off, PkIndexMode::On] {
            let ctx = format!("{layout:?} {mode}");
            let mut twin = Twin::new(layout, Keys::Int, default_parts(), 0).await;
            let seeded: Vec<u64> = (0..300).map(|i| 3 * i).collect();
            twin.upsert_keys(&seeded, PkIndexMode::On, 0, None).await;

            // Absent keys inside the seeded range: the index proves the files key-free and,
            // in mode `On`, puts their hashes in the cache under the index-derived signature.
            let cache = Arc::new(ProbeCache::new(64 << 20));
            let (on, _) = twin
                .upsert_keys(&absent(1), PkIndexMode::On, 1, Some(cache.clone()))
                .await;
            assert!(on.files_index_skipped > 0, "{ctx}: {on:?}");

            // Only the files `on` wrote (hashed from their rows) are under the plain
            // signature, so only mode `On` can decide the other files from the cache.
            let (s, _) = twin
                .upsert_keys(&absent(2), mode, 2, Some(cache.clone()))
                .await;
            assert_eq!(s.pk_index_shadow_false_negatives, 0, "{ctx}");
            if mode == PkIndexMode::On {
                assert_eq!(s.files_probed, 0, "{ctx}: {s:?}");
                assert!(s.files_probe_cached > on.files_added, "{ctx}: {s:?}");
            } else {
                assert!(s.files_probe_cached <= on.files_added, "{ctx}: {s:?}");
                assert!(s.files_probed > 0, "{ctx}: {s:?}");
            }
        }
    }
}
