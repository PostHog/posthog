//! Object-store I/O benchmark for the upsert shapes production sees most.
//!
//! Wall clock on a local filesystem does not transfer to S3; the number of GETs, the
//! bytes they fetch, LISTs and PUTs do (each round trip costs tens of ms through the
//! proxy). The `counted://` store below counts them after object_store's range
//! coalescing, so the counts match what the S3 client issues, and can inject a fixed
//! per-request latency so the wall clock becomes a rough S3 proxy too.
//!
//! Scenarios (from the production upsert distribution):
//!   median    partitioned, 60 partitions x 1 file x 200 rows; 34-row update in one
//!             partition (one file probed, ~1 file rewritten)
//!   insert    unpartitioned, 173 files x 5k rows; 10k-row insert-only batch (the
//!             probe-heavy tail: every file's footer and PK column is read)
//!   smallbig  unpartitioned, 60 files x 20k rows; 34-row update touching 2 files
//!   mixed10k  unpartitioned, 60 files x 20k rows; 10k-row update spread over all files
//!   tail23    as median, but 73 partitions and a checkpoint every 25 commits, so the log
//!             holds 23 commits after the last checkpoint (the longest tail production sees)
//!   nockpt    as median, with no checkpoint at all (60 commits to replay)
//!   manysmall unpartitioned, 300 files x 200 rows; 50-row insert-only batch (every small
//!             file is probed)
//!   hourly    partitioned, 2000 partitions x 1 file x 50 rows; 30-row update across 3
//!             partitions
//!   md5wide   string keys shaped like domain names, partition = hash(key) mod P (the
//!             md5-style layout: every batch touches almost every partition), ~16 KiB of
//!             incompressible payload per row; the history is B prior upserts of R new keys,
//!             so each partition holds ~B small files
//!   md5narrow as md5wide with ~200-byte rows
//!
//! `--cold` opens a new handle and empties the process probe cache before every upsert,
//! which is what a fresh loader process sees. `--compact` runs one compaction after the
//! upserts. `--pk-index off|write|shadow|on` sets `UpsertOptions::pk_index` and
//! `--no-probe-cache` turns the probe cache off.
//!
//! The md5 scenarios take `--partitions P --prior-batches B --prior-rows R` (the cached
//! history, built once per parameter set and `--build-pk-index off|on` under `--dir`, the
//! cache root for them), `--batch-rows N --update-ratio U` (the measured batch: U*N keys
//! that exist, the rest new), `--label` and `--markdown`. The history is built with no
//! latency; each run measures a hard-linked copy that is deleted afterwards. Every
//! measured upsert also prints a `RESULT {json}` line for `python/bench/pk_index_bench.py`,
//! and the run fails when an upsert updates or inserts a different number of rows than the
//! batch was built to (an index false negative would show up here).
//!
//! Usage:
//!   cargo run --release -p deltalite-core --example upsert_io -- \
//!     --scenario median [--iters 4] [--latency-ms 20] [--probe-concurrency 8] \
//!     [--max-parallel-files 4] [--dir /path]
//!   cargo run --release -p deltalite-core --example upsert_io -- \
//!     --scenario md5wide --build-pk-index on --pk-index on --batch-rows 1500 \
//!     --update-ratio 0.95 --iters 2 --latency-ms 20 [--dir /tmp/pk_index_bench]
//!
//! `DELTALITE_ADOPT_COMMIT_SNAPSHOT=0` restores the post-commit log refresh, which gives
//! the before/after comparison for the snapshot adoption on one binary.

// The `json!` result line of the md5 scenarios has more fields than the default limit allows.
#![recursion_limit = "256"]

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Instant;

use arrow_array::{Float64Array, Int64Array, RecordBatch, StringArray, TimestampMicrosecondArray};
use arrow_schema::{DataType, Field, Schema, SchemaRef, TimeUnit};
use deltalake::kernel::{DataType as KernelType, StructField};
use deltalake::operations::create::CreateBuilder;
use deltalake::writer::{DeltaWriter, RecordBatchWriter};
use deltalite_core::handle::TableHandle;
use deltalite_core::pkindex::PkIndexMode;
use deltalite_core::table::MultipartConfig;
use deltalite_core::upsert::{UpsertOptions, UpsertStats};
use deltalite_core::ProbeCache;

mod counted {
    use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
    use std::sync::Arc;
    use std::time::Duration;

    use deltalake::logstore::{
        default_logstore, logstore_factories, object_store_factories, LogStore, LogStoreFactory,
        ObjectStoreFactory, StorageConfig,
    };
    use deltalake::{DeltaResult, Path};
    use futures::stream::BoxStream;
    use object_store::local::LocalFileSystem;
    use object_store::{
        coalesce_ranges, CopyOptions, GetOptions, GetResult, ListResult, MultipartUpload,
        ObjectMeta, ObjectStore, PutMultipartOptions, PutOptions, PutPayload, PutResult,
        RenameOptions, OBJECT_STORE_COALESCE_DEFAULT,
    };

    pub static GETS: AtomicUsize = AtomicUsize::new(0);
    pub static HEADS: AtomicUsize = AtomicUsize::new(0);
    pub static GET_BYTES: AtomicU64 = AtomicU64::new(0);
    pub static LISTS: AtomicUsize = AtomicUsize::new(0);
    pub static WRITES: AtomicUsize = AtomicUsize::new(0);
    pub static PUT_BYTES: AtomicU64 = AtomicU64::new(0);
    pub static LATENCY_MS: AtomicU64 = AtomicU64::new(0);
    pub static TRACE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    /// Summed time of GET and PUT requests (injected latency included), and the time at
    /// least one request was in flight. Wall time minus busy time is work with no request
    /// in flight: CPU and local disk on the critical path.
    pub static GET_NS: AtomicU64 = AtomicU64::new(0);
    pub static PUT_NS: AtomicU64 = AtomicU64::new(0);
    pub static BUSY_NS: AtomicU64 = AtomicU64::new(0);
    pub static PEAK_IN_FLIGHT: AtomicUsize = AtomicUsize::new(0);
    static IN_FLIGHT: std::sync::Mutex<(usize, Option<std::time::Instant>)> =
        std::sync::Mutex::new((0, None));

    /// Times one request from creation to drop.
    pub struct Timed {
        total: &'static AtomicU64,
        start: std::time::Instant,
    }

    pub fn timed(total: &'static AtomicU64) -> Timed {
        let mut g = IN_FLIGHT.lock().unwrap();
        g.0 += 1;
        if g.0 == 1 {
            g.1 = Some(std::time::Instant::now());
        }
        PEAK_IN_FLIGHT.fetch_max(g.0, Ordering::Relaxed);
        Timed {
            total,
            start: std::time::Instant::now(),
        }
    }

    impl Drop for Timed {
        fn drop(&mut self) {
            self.total
                .fetch_add(self.start.elapsed().as_nanos() as u64, Ordering::Relaxed);
            let mut g = IN_FLIGHT.lock().unwrap();
            g.0 -= 1;
            if g.0 == 0 {
                if let Some(t) = g.1.take() {
                    BUSY_NS.fetch_add(t.elapsed().as_nanos() as u64, Ordering::Relaxed);
                }
            }
        }
    }

    /// CPU time of the whole process (every thread), user plus system, in ms.
    pub fn cpu_ms() -> u64 {
        let stat = std::fs::read_to_string("/proc/self/stat").unwrap_or_default();
        // Fields after the parenthesised command name; utime and stime are the 12th and
        // 13th of them, in clock ticks of 10 ms.
        let rest = stat.rsplit_once(')').map(|(_, r)| r).unwrap_or("");
        let f: Vec<&str> = rest.split_whitespace().collect();
        let ticks = |i: usize| f.get(i).and_then(|v| v.parse::<u64>().ok()).unwrap_or(0);
        (ticks(11) + ticks(12)) * 10
    }

    fn trace(op: &str, what: impl std::fmt::Display) {
        if TRACE.load(Ordering::Relaxed) {
            eprintln!("    [io] {op:<5} {what}");
        }
    }

    /// The last two path segments, enough to tell a log entry from a data file.
    fn tail(p: &Path) -> String {
        let s = p.as_ref();
        let mut parts: Vec<&str> = s.rsplit('/').take(2).collect();
        parts.reverse();
        parts.join("/")
    }

    #[derive(Clone, Copy, Debug, Default)]
    pub struct Snap {
        pub gets: usize,
        pub heads: usize,
        pub get_bytes: u64,
        pub lists: usize,
        pub writes: usize,
        pub put_bytes: u64,
        pub get_ns: u64,
        pub put_ns: u64,
        pub busy_ns: u64,
    }

    pub fn snapshot() -> Snap {
        Snap {
            gets: GETS.load(Ordering::Relaxed),
            heads: HEADS.load(Ordering::Relaxed),
            get_bytes: GET_BYTES.load(Ordering::Relaxed),
            lists: LISTS.load(Ordering::Relaxed),
            writes: WRITES.load(Ordering::Relaxed),
            put_bytes: PUT_BYTES.load(Ordering::Relaxed),
            get_ns: GET_NS.load(Ordering::Relaxed),
            put_ns: PUT_NS.load(Ordering::Relaxed),
            busy_ns: BUSY_NS.load(Ordering::Relaxed),
        }
    }

    impl Snap {
        pub fn delta(&self, since: &Snap) -> Snap {
            Snap {
                gets: self.gets - since.gets,
                heads: self.heads - since.heads,
                get_bytes: self.get_bytes - since.get_bytes,
                lists: self.lists - since.lists,
                writes: self.writes - since.writes,
                put_bytes: self.put_bytes - since.put_bytes,
                get_ns: self.get_ns - since.get_ns,
                put_ns: self.put_ns - since.put_ns,
                busy_ns: self.busy_ns - since.busy_ns,
            }
        }
    }

    async fn delay() {
        let ms = LATENCY_MS.load(Ordering::Relaxed);
        if ms > 0 {
            tokio::time::sleep(Duration::from_millis(ms)).await;
        }
    }

    fn sorted(
        stream: BoxStream<'static, object_store::Result<ObjectMeta>>,
    ) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
        use futures::{StreamExt, TryStreamExt};
        futures::stream::once(async move {
            delay().await;
            let mut items: Vec<ObjectMeta> = stream.try_collect().await?;
            items.sort_by(|a, b| a.location.cmp(&b.location));
            Ok::<_, object_store::Error>(futures::stream::iter(items.into_iter().map(Ok)))
        })
        .try_flatten()
        .boxed()
    }

    /// Counts multipart part bytes (one `put_part` per part) and each part as a write.
    #[derive(Debug)]
    struct CountingUpload(Box<dyn MultipartUpload>);

    #[async_trait::async_trait]
    impl MultipartUpload for CountingUpload {
        fn put_part(&mut self, data: PutPayload) -> object_store::UploadPart {
            WRITES.fetch_add(1, Ordering::Relaxed);
            PUT_BYTES.fetch_add(data.content_length() as u64, Ordering::Relaxed);
            self.0.put_part(data)
        }
        async fn complete(&mut self) -> object_store::Result<PutResult> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            let _t = timed(&PUT_NS);
            delay().await;
            self.0.complete().await
        }
        async fn abort(&mut self) -> object_store::Result<()> {
            self.0.abort().await
        }
    }

    #[derive(Debug)]
    struct CountingStore {
        inner: Arc<dyn ObjectStore>,
    }

    impl std::fmt::Display for CountingStore {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            write!(f, "CountingStore({})", self.inner)
        }
    }

    #[async_trait::async_trait]
    impl ObjectStore for CountingStore {
        async fn put_opts(
            &self,
            location: &Path,
            payload: PutPayload,
            opts: PutOptions,
        ) -> object_store::Result<PutResult> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            PUT_BYTES.fetch_add(payload.content_length() as u64, Ordering::Relaxed);
            trace("PUT", format!("{} {:?}", tail(location), opts.mode));
            let _t = timed(&PUT_NS);
            delay().await;
            self.inner.put_opts(location, payload, opts).await
        }

        async fn put_multipart_opts(
            &self,
            location: &Path,
            opts: PutMultipartOptions,
        ) -> object_store::Result<Box<dyn MultipartUpload>> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            let _t = timed(&PUT_NS);
            delay().await;
            let inner = self.inner.put_multipart_opts(location, opts).await?;
            Ok(Box::new(CountingUpload(inner)))
        }

        async fn get_opts(
            &self,
            location: &Path,
            options: GetOptions,
        ) -> object_store::Result<GetResult> {
            if options.head {
                HEADS.fetch_add(1, Ordering::Relaxed);
            } else {
                GETS.fetch_add(1, Ordering::Relaxed);
            }
            trace(
                if options.head { "HEAD" } else { "GET" },
                format!("{} {:?}", tail(location), options.range),
            );
            let _t = timed(&GET_NS);
            delay().await;
            let head = options.head;
            let r = self.inner.get_opts(location, options).await?;
            if !head {
                GET_BYTES.fetch_add(r.range.end - r.range.start, Ordering::Relaxed);
            }
            Ok(r)
        }

        // Count the coalesced requests the S3 store would issue, not the raw ranges.
        async fn get_ranges(
            &self,
            location: &Path,
            ranges: &[std::ops::Range<u64>],
        ) -> object_store::Result<Vec<bytes::Bytes>> {
            coalesce_ranges(
                ranges,
                |r| async move {
                    use object_store::ObjectStoreExt;
                    self.get_range(location, r).await
                },
                OBJECT_STORE_COALESCE_DEFAULT,
            )
            .await
        }

        fn delete_stream(
            &self,
            locations: BoxStream<'static, object_store::Result<Path>>,
        ) -> BoxStream<'static, object_store::Result<Path>> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            self.inner.delete_stream(locations)
        }

        fn list(
            &self,
            prefix: Option<&Path>,
        ) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
            LISTS.fetch_add(1, Ordering::Relaxed);
            trace("LIST", format!("{:?}", prefix.map(tail)));
            sorted(self.inner.list(prefix))
        }

        fn list_with_offset(
            &self,
            prefix: Option<&Path>,
            offset: &Path,
        ) -> BoxStream<'static, object_store::Result<ObjectMeta>> {
            LISTS.fetch_add(1, Ordering::Relaxed);
            trace(
                "LIST",
                format!("{:?} offset {}", prefix.map(tail), tail(offset)),
            );
            sorted(self.inner.list_with_offset(prefix, offset))
        }

        async fn list_with_delimiter(
            &self,
            prefix: Option<&Path>,
        ) -> object_store::Result<ListResult> {
            LISTS.fetch_add(1, Ordering::Relaxed);
            trace("LIST", format!("{:?} delimiter", prefix.map(tail)));
            delay().await;
            self.inner.list_with_delimiter(prefix).await
        }

        async fn copy_opts(
            &self,
            from: &Path,
            to: &Path,
            options: CopyOptions,
        ) -> object_store::Result<()> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            self.inner.copy_opts(from, to, options).await
        }

        async fn rename_opts(
            &self,
            from: &Path,
            to: &Path,
            options: RenameOptions,
        ) -> object_store::Result<()> {
            WRITES.fetch_add(1, Ordering::Relaxed);
            self.inner.rename_opts(from, to, options).await
        }
    }

    #[derive(Debug, Default)]
    struct Factory;

    impl ObjectStoreFactory for Factory {
        fn parse_url_opts(
            &self,
            url: &url::Url,
            _config: &StorageConfig,
        ) -> DeltaResult<(Arc<dyn ObjectStore>, Path)> {
            let store = CountingStore {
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

    pub fn register() {
        let scheme = url::Url::parse("counted://").expect("static url");
        object_store_factories().insert(scheme.clone(), Arc::new(Factory));
        logstore_factories().insert(scheme, Arc::new(Factory));
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Scenario {
    Median,
    Insert,
    SmallBig,
    Mixed10k,
    Tail23,
    NoCkpt,
    ManySmall,
    Hourly,
    Md5Wide,
    Md5Narrow,
}

impl Scenario {
    fn parse(s: &str) -> Self {
        match s {
            "median" => Self::Median,
            "insert" => Self::Insert,
            "smallbig" => Self::SmallBig,
            "mixed10k" => Self::Mixed10k,
            "tail23" => Self::Tail23,
            "nockpt" => Self::NoCkpt,
            "manysmall" => Self::ManySmall,
            "hourly" => Self::Hourly,
            "md5wide" => Self::Md5Wide,
            "md5narrow" => Self::Md5Narrow,
            other => panic!("unknown scenario {other}"),
        }
    }
    fn name(self) -> &'static str {
        match self {
            Self::Median => "median",
            Self::Insert => "insert",
            Self::SmallBig => "smallbig",
            Self::Mixed10k => "mixed10k",
            Self::Tail23 => "tail23",
            Self::NoCkpt => "nockpt",
            Self::ManySmall => "manysmall",
            Self::Hourly => "hourly",
            Self::Md5Wide => "md5wide",
            Self::Md5Narrow => "md5narrow",
        }
    }
    fn partitioned(self) -> bool {
        matches!(
            self,
            Self::Median
                | Self::Tail23
                | Self::NoCkpt
                | Self::Hourly
                | Self::Md5Wide
                | Self::Md5Narrow
        )
    }
    fn checkpoint_interval(self) -> &'static str {
        match self {
            Self::Tail23 => "25",
            Self::NoCkpt => "100000",
            _ => "10",
        }
    }
    /// Files written per fixture commit.
    fn files_per_commit(self) -> usize {
        match self {
            Self::Hourly => 40,
            Self::ManySmall => 4,
            _ => 1,
        }
    }
    fn files(self) -> usize {
        match self {
            Self::Median | Self::NoCkpt => 60,
            Self::Tail23 => 73,
            Self::Insert => 173,
            Self::SmallBig | Self::Mixed10k => 60,
            Self::ManySmall => 300,
            Self::Hourly => 2000,
            Self::Md5Wide | Self::Md5Narrow => 0,
        }
    }
    fn rows_per_file(self) -> usize {
        match self {
            Self::Median | Self::Tail23 | Self::NoCkpt | Self::ManySmall => 200,
            Self::Hourly => 50,
            Self::Insert => 5_000,
            Self::SmallBig | Self::Mixed10k => 20_000,
            Self::Md5Wide | Self::Md5Narrow => 0,
        }
    }
}

struct Args {
    scenario: Scenario,
    iters: usize,
    latency_ms: u64,
    probe_concurrency: usize,
    max_parallel_files: usize,
    dir: Option<PathBuf>,
    cold: bool,
    compact: bool,
    pk_index: PkIndexMode,
    no_probe_cache: bool,
    max_parallel_partitions: usize,
    md5: Md5Args,
}

/// Parameters of the md5 scenarios.
struct Md5Args {
    partitions: usize,
    prior_batches: usize,
    prior_rows: usize,
    batch_rows: usize,
    update_ratio: f64,
    build_pk_index: PkIndexMode,
    label: String,
    markdown: bool,
}

fn parse_args() -> Args {
    let mut args = Args {
        scenario: Scenario::Median,
        iters: 4,
        latency_ms: 0,
        probe_concurrency: 8,
        max_parallel_files: 4,
        dir: None,
        cold: false,
        compact: false,
        pk_index: PkIndexMode::Off,
        no_probe_cache: false,
        max_parallel_partitions: UpsertOptions::default().max_parallel_partitions,
        md5: Md5Args {
            partitions: 256,
            prior_batches: 40,
            prior_rows: 1_500,
            batch_rows: 1_500,
            update_ratio: 0.0,
            build_pk_index: PkIndexMode::Off,
            label: String::new(),
            markdown: false,
        },
    };
    // nosemgrep: rust.lang.security.args.args
    let mut it = std::env::args().skip(1);
    while let Some(flag) = it.next() {
        if flag == "--cold" {
            args.cold = true;
            continue;
        }
        if flag == "--compact" {
            args.compact = true;
            continue;
        }
        if flag == "--no-probe-cache" {
            args.no_probe_cache = true;
            continue;
        }
        if flag == "--markdown" {
            args.md5.markdown = true;
            continue;
        }
        let mut take = |name: &str| it.next().unwrap_or_else(|| panic!("{name} needs a value"));
        match flag.as_str() {
            "--scenario" => args.scenario = Scenario::parse(&take("--scenario")),
            "--iters" => args.iters = take("--iters").parse().expect("--iters"),
            "--latency-ms" => args.latency_ms = take("--latency-ms").parse().expect("--latency-ms"),
            "--probe-concurrency" => {
                args.probe_concurrency = take("--probe-concurrency")
                    .parse()
                    .expect("--probe-concurrency")
            }
            "--max-parallel-files" => {
                args.max_parallel_files = take("--max-parallel-files")
                    .parse()
                    .expect("--max-parallel-files")
            }
            "--dir" => args.dir = Some(PathBuf::from(take("--dir"))),
            "--pk-index" => args.pk_index = take("--pk-index").parse().expect("--pk-index"),
            "--max-parallel-partitions" => {
                args.max_parallel_partitions = take("--max-parallel-partitions")
                    .parse()
                    .expect("--max-parallel-partitions")
            }
            "--partitions" => {
                args.md5.partitions = take("--partitions").parse().expect("--partitions")
            }
            "--prior-batches" => {
                args.md5.prior_batches = take("--prior-batches").parse().expect("--prior-batches")
            }
            "--prior-rows" => {
                args.md5.prior_rows = take("--prior-rows").parse().expect("--prior-rows")
            }
            "--batch-rows" => {
                args.md5.batch_rows = take("--batch-rows").parse().expect("--batch-rows")
            }
            "--update-ratio" => {
                args.md5.update_ratio = take("--update-ratio").parse().expect("--update-ratio")
            }
            "--build-pk-index" => {
                args.md5.build_pk_index =
                    take("--build-pk-index").parse().expect("--build-pk-index")
            }
            "--label" => args.md5.label = take("--label"),
            other => panic!("unknown flag {other}"),
        }
    }
    args
}

fn arrow_schema(partitioned: bool) -> SchemaRef {
    let mut fields = vec![Field::new("id", DataType::Utf8, true)];
    if partitioned {
        fields.push(Field::new("p", DataType::Utf8, true));
    }
    for i in 0..4 {
        fields.push(Field::new(format!("i{i}"), DataType::Int64, true));
    }
    for i in 0..4 {
        fields.push(Field::new(format!("f{i}"), DataType::Float64, true));
    }
    for i in 0..3 {
        fields.push(Field::new(format!("s{i}"), DataType::Utf8, true));
    }
    fields.push(Field::new(
        "ts",
        DataType::Timestamp(TimeUnit::Microsecond, None),
        true,
    ));
    Arc::new(Schema::new(fields))
}

/// Deterministic UUID-shaped PK, random-looking so min/max stats prune nothing.
fn pk(ns: &str, i: usize) -> String {
    uuid::Uuid::new_v5(&uuid::Uuid::NAMESPACE_OID, format!("{ns}:{i}").as_bytes()).to_string()
}

/// `rows` rows whose ids are `pk(ns, ids[r])`; `salt` varies payloads so a rewrite
/// really changes bytes.
fn batch(
    schema: &SchemaRef,
    partitioned: bool,
    partition: usize,
    ns: &str,
    ids: &[usize],
    salt: usize,
) -> RecordBatch {
    let n = ids.len();
    let mut cols: Vec<Arc<dyn arrow_array::Array>> = Vec::new();
    cols.push(Arc::new(StringArray::from(
        ids.iter().map(|i| pk(ns, *i)).collect::<Vec<_>>(),
    )));
    if partitioned {
        cols.push(Arc::new(StringArray::from(vec![
            format!("p{partition}");
            n
        ])));
    }
    for c in 0..4u64 {
        cols.push(Arc::new(Int64Array::from(
            ids.iter()
                .map(|i| ((*i as u64).wrapping_mul(0x9E37 + c) ^ salt as u64) as i64 % 1_000_000)
                .collect::<Vec<_>>(),
        )));
    }
    for c in 0..4u64 {
        cols.push(Arc::new(Float64Array::from(
            ids.iter()
                .map(|i| ((*i as u64 * (c + 3) + salt as u64) % 10_007) as f64 / 7.0)
                .collect::<Vec<_>>(),
        )));
    }
    for c in 0..3usize {
        cols.push(Arc::new(StringArray::from(
            ids.iter()
                .map(|i| {
                    format!(
                        "value-{c}-{:05}-{:06x}",
                        (i * 7919 + salt) % 50_000,
                        (i * 104729 + c) % 0xFFFFFF
                    )
                })
                .collect::<Vec<_>>(),
        )));
    }
    cols.push(Arc::new(TimestampMicrosecondArray::from(
        ids.iter()
            .map(|i| 1_700_000_000_000_000 + (*i as i64) * 1_000 + salt as i64)
            .collect::<Vec<_>>(),
    )));
    RecordBatch::try_new(schema.clone(), cols).expect("batch")
}

async fn create_table(uri: &str, partitioned: bool, interval: &str) -> deltalake::DeltaTable {
    let mut cols = vec![StructField::new("id", KernelType::STRING, true)];
    if partitioned {
        cols.push(StructField::new("p", KernelType::STRING, true));
    }
    for i in 0..4 {
        cols.push(StructField::new(format!("i{i}"), KernelType::LONG, true));
    }
    for i in 0..4 {
        cols.push(StructField::new(format!("f{i}"), KernelType::DOUBLE, true));
    }
    for i in 0..3 {
        cols.push(StructField::new(format!("s{i}"), KernelType::STRING, true));
    }
    cols.push(StructField::new("ts", KernelType::TIMESTAMP_NTZ, true));
    let mut b = CreateBuilder::new()
        .with_location(uri)
        .with_columns(cols)
        .with_configuration_property(deltalake::TableProperty::CheckpointInterval, Some(interval));
    if partitioned {
        b = b.with_partition_columns(vec!["p".to_string()]);
    }
    b.await.expect("create table")
}

/// One file per commit: file `f` holds rows `f*rows_per_file .. (f+1)*rows_per_file`
/// of namespace "base" (partition `f` when partitioned).
async fn build_fixture(uri: &str, sc: Scenario, schema: &SchemaRef) {
    let mut table = create_table(uri, sc.partitioned(), sc.checkpoint_interval()).await;
    let mut writer = RecordBatchWriter::for_table(&table).expect("writer");
    for f in 0..sc.files() {
        let ids: Vec<usize> = (f * sc.rows_per_file()..(f + 1) * sc.rows_per_file()).collect();
        let b = batch(schema, sc.partitioned(), f, "base", &ids, 0);
        writer.write(b).await.expect("write");
        if sc.partitioned() {
            if (f + 1) % sc.files_per_commit() == 0 || f + 1 == sc.files() {
                writer.flush_and_commit(&mut table).await.expect("commit");
            }
        } else {
            // One file per flush; several flushes per commit.
            if (f + 1) % sc.files_per_commit() == 0 || f + 1 == sc.files() {
                writer.flush_and_commit(&mut table).await.expect("commit");
            } else {
                writer.flush().await.expect("flush");
            }
        }
        if (f + 1) % 50 == 0 {
            eprintln!("  fixture: {} / {} files", f + 1, sc.files());
        }
    }
}

fn copy_tree(src: &std::path::Path, dst: &std::path::Path) {
    std::fs::create_dir_all(dst).expect("mkdir copy target");
    for entry in std::fs::read_dir(src).expect("read fixture dir") {
        let entry = entry.expect("dir entry");
        let to = dst.join(entry.file_name());
        if entry.file_type().expect("file type").is_dir() {
            copy_tree(&entry.path(), &to);
        } else {
            std::fs::copy(entry.path(), &to).expect("copy fixture file");
        }
    }
}

/// The batch for iteration `i` of a scenario.
fn scenario_batch(sc: Scenario, schema: &SchemaRef, i: usize) -> RecordBatch {
    let rpf = sc.rows_per_file();
    match sc {
        Scenario::ManySmall => {
            let ids: Vec<usize> = (i * 50..(i + 1) * 50).collect();
            batch(schema, false, 0, &format!("new{i}"), &ids, 1000 + i)
        }
        Scenario::Hourly => {
            // 10 rows in each of 3 partitions. One batch per partition, concatenated.
            let parts: Vec<RecordBatch> = (0..3)
                .map(|k| {
                    let p = (i * 3 + k) % sc.files();
                    let ids: Vec<usize> = (p * rpf..p * rpf + 10).collect();
                    batch(schema, true, p, "base", &ids, 1000 + i)
                })
                .collect();
            arrow_select::concat::concat_batches(schema, &parts).expect("concat")
        }
        Scenario::Median | Scenario::Tail23 | Scenario::NoCkpt => {
            let p = i % sc.files();
            let ids: Vec<usize> = (p * rpf..p * rpf + 34).collect();
            batch(schema, true, p, "base", &ids, 1000 + i)
        }
        Scenario::Insert => {
            let ids: Vec<usize> = (i * 10_000..(i + 1) * 10_000).collect();
            batch(schema, false, 0, &format!("new{i}"), &ids, 1000 + i)
        }
        Scenario::SmallBig => {
            // 34 rows in two files, moving along the table each iteration.
            let f0 = (2 * i) % sc.files();
            let f1 = (2 * i + 1) % sc.files();
            let mut ids: Vec<usize> = (f0 * rpf..f0 * rpf + 17).collect();
            ids.extend(f1 * rpf..f1 * rpf + 17);
            batch(schema, false, 0, "base", &ids, 1000 + i)
        }
        Scenario::Mixed10k => {
            let total = sc.files() * rpf;
            let step = total / 10_000;
            let ids: Vec<usize> = (0..10_000).map(|k| (k * step + i) % total).collect();
            batch(schema, false, 0, "base", &ids, 1000 + i)
        }
        Scenario::Md5Wide | Scenario::Md5Narrow => unreachable!("md5 scenarios run in md5::run"),
    }
}

fn ms(from: Instant) -> f64 {
    from.elapsed().as_secs_f64() * 1000.0
}

#[tokio::main]
async fn main() {
    let args = parse_args();
    let sc = args.scenario;
    if matches!(sc, Scenario::Md5Wide | Scenario::Md5Narrow) {
        md5::run(&args).await;
        return;
    }
    let schema = arrow_schema(sc.partitioned());

    let dir = args.dir.clone().unwrap_or_else(|| {
        // nosemgrep: rust.lang.security.temp-dir.temp-dir
        std::env::temp_dir().join(format!("deltalite-upsert-io-{}", sc.name()))
    });
    let marker = dir.join(".fixture-complete");
    if !marker.exists() {
        if dir.exists() {
            std::fs::remove_dir_all(&dir).expect("clear partial fixture");
        }
        std::fs::create_dir_all(&dir).expect("mkdir fixture");
        eprintln!("building fixture {} at {}", sc.name(), dir.display());
        let started = Instant::now();
        build_fixture(&dir.to_string_lossy(), sc, &schema).await;
        std::fs::write(&marker, b"ok").expect("write marker");
        eprintln!("fixture built in {:.1}s", started.elapsed().as_secs_f64());
    }

    let run_dir = dir.with_file_name(format!(
        "{}-run",
        dir.file_name().unwrap().to_string_lossy()
    ));
    if run_dir.exists() {
        std::fs::remove_dir_all(&run_dir).expect("clear run dir");
    }
    copy_tree(&dir, &run_dir);
    counted::register();
    counted::LATENCY_MS.store(args.latency_ms, std::sync::atomic::Ordering::Relaxed);
    counted::TRACE.store(
        std::env::var("UPSERT_IO_TRACE").is_ok(),
        std::sync::atomic::Ordering::Relaxed,
    );
    let uri = format!("counted://{}", run_dir.to_string_lossy());
    let so: HashMap<String, String> = HashMap::new();

    let opts = UpsertOptions {
        primary_keys: vec!["id".to_string()],
        partition_key: sc.partitioned().then(|| "p".to_string()),
        probe_concurrency: args.probe_concurrency,
        max_parallel_files: args.max_parallel_files,
        max_parallel_partitions: args.max_parallel_partitions,
        pk_index: args.pk_index,
        probe_cache: (!args.no_probe_cache).then(|| ProbeCache::global().clone()),
        ..Default::default()
    };
    println!(
        "upsert_io scenario={} iters={} latency_ms={} probe_concurrency={} max_parallel_files={} pk_index={} probe_cache={}",
        sc.name(),
        args.iters,
        args.latency_ms,
        args.probe_concurrency,
        args.max_parallel_files,
        args.pk_index,
        !args.no_probe_cache,
    );

    let c0 = counted::snapshot();
    let t = Instant::now();
    let mut handle = TableHandle::open(uri.clone(), so.clone())
        .await
        .expect("open");
    let open_ms = ms(t);
    let d = counted::snapshot().delta(&c0);
    println!(
        "open_handle      gets {:4} ({:7.2} MB)  heads {:3}  lists {:3}  writes {:3}  wall {:8.1} ms",
        d.gets,
        d.get_bytes as f64 / 1e6,
        d.heads,
        d.lists,
        d.writes,
        open_ms
    );
    println!(
        "{:<4} {:>5} {:>9} {:>5} {:>6} {:>9} {:>9} {:>10} {:>7} {:>6} {:>6} {:>6} {:>8}",
        "iter",
        "gets",
        "get_MB",
        "lists",
        "writes",
        "put_MB",
        "wall_ms",
        "rewrite_ms",
        "open_ms",
        "probed",
        "rm",
        "add",
        "copied"
    );
    let run_started = Instant::now();
    let run_c0 = counted::snapshot();
    for i in 0..args.iters {
        let b = scenario_batch(sc, &schema, i);
        let c = counted::snapshot();
        let t = Instant::now();
        if args.cold {
            ProbeCache::global().clear();
            handle = TableHandle::open(uri.clone(), so.clone())
                .await
                .expect("open");
        }
        let stats = handle
            .upsert(
                vec![b],
                schema.clone(),
                opts.clone(),
                MultipartConfig::default(),
            )
            .await
            .expect("upsert");
        let wall = ms(t);
        let d = counted::snapshot().delta(&c);
        println!(
            "{:<4} {:>5} {:>9.2} {:>5} {:>6} {:>9.2} {:>9.1} {:>10} {:>7} {:>6} {:>6} {:>6} {:>8}",
            i,
            d.gets,
            d.get_bytes as f64 / 1e6,
            d.lists,
            d.writes,
            d.put_bytes as f64 / 1e6,
            wall,
            stats.rewrite_ms,
            stats.open_ms,
            stats.files_probed,
            stats.files_removed,
            stats.files_added,
            stats.rows_copied,
        );
    }
    let d = counted::snapshot().delta(&run_c0);
    println!(
        "total{}  gets {:5} ({:8.2} MB)  heads {:3}  lists {:4}  writes {:4}  wall {:9.1} ms",
        if args.cold { " (cold)" } else { "       " },
        d.gets,
        d.get_bytes as f64 / 1e6,
        d.heads,
        d.lists,
        d.writes,
        ms(run_started)
    );
    if args.compact {
        let c = counted::snapshot();
        let t = Instant::now();
        let stats = handle
            .compact(
                deltalite_core::CompactOptions::default(),
                MultipartConfig::default(),
            )
            .await
            .expect("compact");
        let d = counted::snapshot().delta(&c);
        println!(
            "compact          gets {:4} ({:7.2} MB)  heads {:3}  lists {:3}  writes {:3}  wall {:8.1} ms  {:?}",
            d.gets,
            d.get_bytes as f64 / 1e6,
            d.heads,
            d.lists,
            d.writes,
            ms(t),
            stats
        );
    }
    // A refresh with nothing new to read: what one log refresh costs.
    let c = counted::snapshot();
    let t = Instant::now();
    handle.refresh().await.expect("refresh");
    let d = counted::snapshot().delta(&c);
    println!(
        "refresh_noop     gets {:4} ({:7.2} MB)  lists {:3}  writes {:3}  wall {:8.1} ms",
        d.gets,
        d.get_bytes as f64 / 1e6,
        d.lists,
        d.writes,
        ms(t)
    );
}

/// The md5-partitioned scenarios. The history is built once per parameter set into a
/// cache directory; every run measures a copy whose data files are hard links (files are
/// immutable, so a run cannot change the cached table) and whose log is copied.
mod md5 {
    use super::*;
    use arrow_array::BinaryArray;
    use std::path::Path;

    const WORDS: [&str; 8] = [
        "shop", "blog", "news", "app", "mail", "cloud", "store", "media",
    ];
    const TLDS: [&str; 4] = ["example.com", "example.net", "example.org", "test"];
    /// Key ids of the measured batches' new keys start here, far above any history id.
    const NEW_KEY_BASE: u64 = 1_000_000_000;

    pub fn payload_bytes(sc: Scenario) -> usize {
        match sc {
            Scenario::Md5Wide => 16 * 1024,
            _ => 160,
        }
    }

    pub fn fixture_name(sc: Scenario, a: &Md5Args) -> String {
        format!(
            "{}-p{}-b{}-r{}-{}",
            sc.name(),
            a.partitions,
            a.prior_batches,
            a.prior_rows,
            a.build_pk_index
        )
    }

    /// A string key shaped like a domain name.
    fn key(i: u64) -> String {
        format!(
            "{}-{:x}.{}",
            WORDS[(i % 8) as usize],
            i,
            TLDS[((i / 8) % 4) as usize]
        )
    }

    fn splitmix(state: &mut u64) -> u64 {
        *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = *state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    fn schema() -> SchemaRef {
        Arc::new(Schema::new(vec![
            Field::new("id", DataType::Utf8, true),
            Field::new("p", DataType::Utf8, true),
            Field::new("updated_at", DataType::Int64, true),
            Field::new("payload", DataType::Binary, true),
        ]))
    }

    /// Rows for key ids `ids`. The partition is hash(key) mod P as a decimal string: xxh64
    /// stands in for md5, only the uniform spread matters. The payload is pseudo-random,
    /// so parquet cannot compress it, and `salt` changes it so a rewrite writes new bytes.
    fn rows(
        schema: &SchemaRef,
        ids: &[u64],
        partitions: usize,
        payload: usize,
        salt: u64,
    ) -> RecordBatch {
        let keys: Vec<String> = ids.iter().map(|i| key(*i)).collect();
        let parts: Vec<String> = keys
            .iter()
            .map(|k| {
                (twox_hash::XxHash64::oneshot(0, k.as_bytes()) % partitions as u64).to_string()
            })
            .collect();
        let payloads = BinaryArray::from_iter_values(ids.iter().map(|i| {
            let mut st = i.wrapping_mul(0x2545_F491_4F6C_DD1D) ^ salt;
            let mut v = Vec::with_capacity(payload + 8);
            while v.len() < payload {
                v.extend_from_slice(&splitmix(&mut st).to_le_bytes());
            }
            v.truncate(payload);
            v
        }));
        RecordBatch::try_new(
            schema.clone(),
            vec![
                Arc::new(StringArray::from(keys)),
                Arc::new(StringArray::from(parts)),
                Arc::new(Int64Array::from(
                    ids.iter()
                        .map(|i| 1_700_000_000_000 + (*i as i64) + salt as i64)
                        .collect::<Vec<_>>(),
                )),
                Arc::new(payloads),
            ],
        )
        .expect("batch")
    }

    fn options(args: &Args, mode: PkIndexMode) -> UpsertOptions {
        UpsertOptions {
            primary_keys: vec!["id".to_string()],
            partition_key: Some("p".to_string()),
            probe_concurrency: args.probe_concurrency,
            max_parallel_files: args.max_parallel_files,
            max_parallel_partitions: args.max_parallel_partitions,
            pk_index: mode,
            probe_cache: (!args.no_probe_cache).then(|| ProbeCache::global().clone()),
            ..Default::default()
        }
    }

    /// B upserts of R new keys each, through deltalite itself so `--build-pk-index on`
    /// gives indexed files and `off` gives legacy (UUIDv4) files.
    async fn build(dir: &Path, sc: Scenario, args: &Args) {
        let a = &args.md5;
        let uri = format!("counted://{}", dir.to_string_lossy());
        CreateBuilder::new()
            .with_location(dir.to_string_lossy())
            .with_columns(vec![
                StructField::new("id", KernelType::STRING, true),
                StructField::new("p", KernelType::STRING, true),
                StructField::new("updated_at", KernelType::LONG, true),
                StructField::new("payload", KernelType::BINARY, true),
            ])
            .with_partition_columns(vec!["p".to_string()])
            .with_configuration_property(deltalake::TableProperty::CheckpointInterval, Some("10"))
            .await
            .expect("create table");
        let schema = schema();
        let opts = UpsertOptions {
            max_parallel_partitions: 6,
            probe_cache: Some(ProbeCache::global().clone()),
            ..options(args, a.build_pk_index)
        };
        let mut handle = TableHandle::open(uri, HashMap::new()).await.expect("open");
        let started = Instant::now();
        for b in 0..a.prior_batches {
            let r = a.prior_rows as u64;
            let ids: Vec<u64> = (b as u64 * r..(b as u64 + 1) * r).collect();
            let batch = rows(&schema, &ids, a.partitions, payload_bytes(sc), b as u64);
            handle
                .upsert(
                    vec![batch],
                    schema.clone(),
                    opts.clone(),
                    MultipartConfig::default(),
                )
                .await
                .expect("history upsert");
            if (b + 1) % 5 == 0 || b + 1 == a.prior_batches {
                eprintln!(
                    "  history: {} / {} batches ({:.0}s)",
                    b + 1,
                    a.prior_batches,
                    started.elapsed().as_secs_f64()
                );
            }
        }
    }

    /// Key ids of measured batch `iter`: round(N * U) distinct history keys (a different
    /// pseudo-random draw per iteration), then new keys.
    fn measured_ids(a: &Md5Args, iter: usize) -> (Vec<u64>, usize) {
        let pool = (a.prior_batches * a.prior_rows) as u64;
        let updates = ((a.batch_rows as f64 * a.update_ratio).round() as usize)
            .min(a.batch_rows)
            .min(pool as usize);
        let mut st = 0x5EED_u64 ^ (iter as u64 + 1).wrapping_mul(0x9E37_79B9_7F4A_7C15);
        let mut ids: Vec<u64> = (0..pool).collect();
        for k in 0..updates {
            let j = k + (splitmix(&mut st) % (pool - k as u64)) as usize;
            ids.swap(k, j);
        }
        ids.truncate(updates);
        let first_new = NEW_KEY_BASE + iter as u64 * 100_000_000;
        ids.extend(first_new..first_new + (a.batch_rows - updates) as u64);
        (ids, updates)
    }

    /// Hard-links every file of `src` into `dst`, except `_delta_log`, which is copied
    /// because the log store overwrites `_last_checkpoint`.
    fn link_tree(src: &Path, dst: &Path) {
        std::fs::create_dir_all(dst).expect("mkdir run dir");
        for entry in std::fs::read_dir(src).expect("read fixture dir") {
            let entry = entry.expect("dir entry");
            let to = dst.join(entry.file_name());
            if entry.file_type().expect("file type").is_dir() {
                if entry.file_name() == "_delta_log" {
                    copy_tree(&entry.path(), &to);
                } else {
                    link_tree(&entry.path(), &to);
                }
            } else if std::fs::hard_link(entry.path(), &to).is_err() {
                std::fs::copy(entry.path(), &to).expect("copy fixture file");
            }
        }
    }

    fn count_parquet(dir: &Path) -> usize {
        let mut n = 0;
        for entry in std::fs::read_dir(dir).expect("read dir") {
            let entry = entry.expect("dir entry");
            let name = entry.file_name();
            if entry.file_type().expect("file type").is_dir() {
                if !name.to_string_lossy().starts_with('_') {
                    n += count_parquet(&entry.path());
                }
            } else if name.to_string_lossy().ends_with(".parquet") {
                n += 1;
            }
        }
        n
    }

    struct Row {
        iter: usize,
        wall_ms: f64,
        io: counted::Snap,
        stats: UpsertStats,
    }

    pub async fn run(args: &Args) {
        let a = &args.md5;
        let sc = args.scenario;
        let root = args
            .dir
            .clone()
            .unwrap_or_else(|| PathBuf::from("/tmp/pk_index_bench"));
        let name = fixture_name(sc, a);
        let base = root.join(&name);
        counted::register();
        counted::LATENCY_MS.store(0, std::sync::atomic::Ordering::Relaxed);
        let marker = base.join(".fixture-complete");
        if !marker.exists() {
            if base.exists() {
                std::fs::remove_dir_all(&base).expect("clear partial fixture");
            }
            std::fs::create_dir_all(&base).expect("mkdir fixture");
            eprintln!("building history {name} at {}", base.display());
            let started = Instant::now();
            build(&base, sc, args).await;
            std::fs::write(&marker, b"ok").expect("write marker");
            eprintln!("history built in {:.1}s", started.elapsed().as_secs_f64());
        }
        let run_dir = root.join(format!("{name}-run"));
        if run_dir.exists() {
            std::fs::remove_dir_all(&run_dir).expect("clear run dir");
        }
        link_tree(&base, &run_dir);
        let live_files = count_parquet(&run_dir);
        counted::LATENCY_MS.store(args.latency_ms, std::sync::atomic::Ordering::Relaxed);
        counted::TRACE.store(
            std::env::var("UPSERT_IO_TRACE").is_ok(),
            std::sync::atomic::Ordering::Relaxed,
        );
        let uri = format!("counted://{}", run_dir.to_string_lossy());
        let schema = schema();
        let opts = options(args, args.pk_index);
        println!(
            "upsert_io scenario={} label={:?} history={} live_files={} batch_rows={} update_ratio={} \
             iters={} cold={} latency_ms={} pk_index={} probe_cache={} max_parallel_partitions={} \
             probe_concurrency={} max_parallel_files={}",
            sc.name(),
            a.label,
            name,
            live_files,
            a.batch_rows,
            a.update_ratio,
            args.iters,
            args.cold,
            args.latency_ms,
            args.pk_index,
            !args.no_probe_cache,
            args.max_parallel_partitions,
            args.probe_concurrency,
            args.max_parallel_files,
        );
        println!(
            "{:<4} {:>9} {:>6} {:>6} {:>6} {:>6} {:>6} {:>8} {:>5} {:>5} {:>7} {:>6} {:>6}",
            "iter",
            "wall_ms",
            "probed",
            "cached",
            "idx",
            "unk",
            "gets",
            "get_MB",
            "lists",
            "puts",
            "seg_KB",
            "learn",
            "rm"
        );
        // A fresh process: nothing cached from the history build.
        ProbeCache::global().clear();
        let mut handle: Option<TableHandle> = None;
        let mut out = Vec::new();
        let mut failed = false;
        for i in 0..args.iters {
            let (ids, updates) = measured_ids(a, i);
            let batch = rows(
                &schema,
                &ids,
                a.partitions,
                payload_bytes(sc),
                1000 + i as u64,
            );
            let c = counted::snapshot();
            let cpu0 = counted::cpu_ms();
            counted::PEAK_IN_FLIGHT.store(0, std::sync::atomic::Ordering::Relaxed);
            let t = Instant::now();
            // The open of a fresh process counts toward its first upsert.
            if args.cold || handle.is_none() {
                if args.cold {
                    ProbeCache::global().clear();
                }
                handle = Some(
                    TableHandle::open(uri.clone(), HashMap::new())
                        .await
                        .expect("open"),
                );
            }
            let stats = handle
                .as_mut()
                .expect("handle")
                .upsert(
                    vec![batch],
                    schema.clone(),
                    opts.clone(),
                    MultipartConfig::default(),
                )
                .await
                .expect("upsert");
            let wall_ms = ms(t);
            let cpu_ms = counted::cpu_ms() - cpu0;
            let io = counted::snapshot().delta(&c);
            let peak_in_flight = counted::PEAK_IN_FLIGHT.load(std::sync::atomic::Ordering::Relaxed);
            if stats.rows_updated != updates || stats.rows_inserted != a.batch_rows - updates {
                failed = true;
                eprintln!(
                    "CHECK FAILED iter {i}: rows_updated {} (want {updates}), rows_inserted {} (want {})",
                    stats.rows_updated,
                    stats.rows_inserted,
                    a.batch_rows - updates
                );
            }
            println!(
                "{:<4} {:>9.1} {:>6} {:>6} {:>6} {:>6} {:>6} {:>8.2} {:>5} {:>5} {:>7.1} {:>6} {:>6}",
                i,
                wall_ms,
                stats.files_probed,
                stats.files_probe_cached,
                stats.files_index_hit + stats.files_index_skipped,
                stats.files_index_unknown,
                io.gets,
                io.get_bytes as f64 / 1e6,
                io.lists,
                io.writes,
                stats.pk_index_segment_bytes as f64 / 1024.0,
                stats.pk_index_learned_entries,
                stats.files_removed,
            );
            let result = serde_json::json!({
                "label": a.label,
                "scenario": sc.name(),
                "history": name,
                "partitions": a.partitions,
                "prior_batches": a.prior_batches,
                "prior_rows": a.prior_rows,
                "payload_bytes": payload_bytes(sc),
                "live_files": live_files,
                "batch_rows": a.batch_rows,
                "update_ratio": a.update_ratio,
                "build_pk_index": a.build_pk_index.as_str(),
                "pk_index": args.pk_index.as_str(),
                "probe_cache": !args.no_probe_cache,
                "cold": args.cold || i == 0,
                "latency_ms": args.latency_ms,
                "max_parallel_partitions": args.max_parallel_partitions,
                "probe_concurrency": args.probe_concurrency,
                "max_parallel_files": args.max_parallel_files,
                "iter": i,
                "wall_ms": wall_ms,
                "gets": io.gets,
                "get_bytes": io.get_bytes,
                "heads": io.heads,
                "lists": io.lists,
                "puts": io.writes,
                "put_bytes": io.put_bytes,
                "files_probed": stats.files_probed,
                "files_probe_cached": stats.files_probe_cached,
                "files_index_hit": stats.files_index_hit,
                "files_index_skipped": stats.files_index_skipped,
                "files_index_unknown": stats.files_index_unknown,
                "files_removed": stats.files_removed,
                "files_added": stats.files_added,
                "partitions_touched": stats.partitions_touched,
                "rows_updated": stats.rows_updated,
                "rows_inserted": stats.rows_inserted,
                "rows_copied": stats.rows_copied,
                "plan_ms": stats.plan_ms,
                "rewrite_ms": stats.rewrite_ms,
                "cpu_ms": cpu_ms,
                "get_wait_ms": io.get_ns / 1_000_000,
                "put_wait_ms": io.put_ns / 1_000_000,
                "io_busy_ms": io.busy_ns / 1_000_000,
                "peak_in_flight": peak_in_flight,
                "commit_ms": stats.commit_ms,
                "pk_index_segments_read": stats.pk_index_segments_read,
                "pk_index_requests": stats.pk_index_requests,
                "pk_index_bytes_read": stats.pk_index_bytes_read,
                "pk_index_read_ms": stats.pk_index_read_ms,
                "pk_index_segment_bytes": stats.pk_index_segment_bytes,
                "pk_index_entries_written": stats.pk_index_entries_written,
                "pk_index_learned_entries": stats.pk_index_learned_entries,
                "pk_index_write_failed": stats.pk_index_write_failed,
                "pk_index_fallbacks": stats.pk_index_fallbacks,
                "check_ok": stats.rows_updated == updates && stats.rows_inserted == a.batch_rows - updates,
            });
            println!("RESULT {result}");
            out.push(Row {
                iter: i,
                wall_ms,
                io,
                stats,
            });
        }
        if a.markdown {
            println!();
            println!(
                "| iter | wall ms | files probed | decided by index | cache hits | GETs | GET MB | LISTs | PUTs | segment KiB |"
            );
            println!("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|");
            for r in &out {
                println!(
                    "| {} | {:.0} | {} | {} | {} | {} | {:.2} | {} | {} | {:.1} |",
                    r.iter,
                    r.wall_ms,
                    r.stats.files_probed,
                    r.stats.files_index_hit + r.stats.files_index_skipped,
                    r.stats.files_probe_cached,
                    r.io.gets,
                    r.io.get_bytes as f64 / 1e6,
                    r.io.lists,
                    r.io.writes,
                    r.stats.pk_index_segment_bytes as f64 / 1024.0,
                );
            }
        }
        drop(handle);
        std::fs::remove_dir_all(&run_dir).expect("remove run dir");
        if failed {
            std::process::exit(1);
        }
    }
}
