# deltalite

Streaming partition-level upsert for Delta tables, replacing delta-rs's SQL
`MERGE` for the warehouse-sync incremental path. delta-rs stays the storage and
protocol layer (log, checkpoints, Parquet encoding, S3 conditional-put commits,
conflict resolution); only the *merge execution* is replaced. Output files go
through deltalite's own streaming writer (`core/src/writer.rs`), which encodes
exactly what delta-rs's `RecordBatchWriter` encodes and builds the same Add-action
statistics (code vendored from delta-rs in `core/src/stats.rs`), without holding a
second copy of each file.

Why: MERGE executes a DataFusion hash join whose memory scales with the scanned
target and which deadlocks under a bounded memory pool
([delta-io/delta-rs#4614](https://github.com/delta-io/delta-rs/issues/4614),
reproduced). deltalite builds a PK hash set over the (small) source, streams the
(large) target one row group at a time, drops replaced rows, writes survivors
plus the source rows, and commits every partition in ONE atomic commit. Peak
memory is bounded by the source and the concurrency knobs — never by table
size. The validation spike measured memory flat from 62k to 1M-row partitions,
~4x below MERGE, at matching write volume via exact content-based file
selection; the semantics are proven by the differential parity suite in
`python/tests/`.

## Layout — and why it is two crates

| Path | What |
|---|---|
| `core/` | `deltalite-core`: all the logic (upsert pipeline, PK set, pruning/probing, persisted PK index, schema casting, decimal realignment, process-global limits, multipart store). Pure Rust, no pyo3. **Workspace member** — normal CI (build, nextest, clippy, fmt) applies. All Rust unit tests live here. |
| `python/` | `deltalite-python`: thin pyo3 binding, built by maturin, imported as `deltalite`. Workspace member shaped like `rust/hogql/parser` (cdylib+rlib, `extension-module`, abi3-py312) — no Rust tests, see below. |
| `python/tests/` | The differential parity suite plus probe/operations/types/crash-redelivery/interop/planner/guard tests (pytest, 159 tests). Runs the same batch sequences through real delta-rs `merge` and through `deltalite.upsert` and asserts identical logical content. |
| `python/harness/` | The two write paths + logical comparison used by the tests. `merge_path` is a faithful transcription of the production incremental branch of `DeltaTableHelper.write_to_deltalake`. |
| `python/deltalite_planner.py` | Rough knob tuning: given concurrent upserts and pod memory, suggests starting values for `max_parallel_partitions` / `max_parallel_files` / the byte budget and the process-global env ceilings. A heuristic, not a capacity model. |

Two crates because pyo3's `extension-module` feature suppresses the libpython
link, so a `cargo test` harness binary for an extension crate **cannot link on
Linux**. `hogql/parser` sidesteps this by having no Rust tests; deltalite needs
Rust unit tests for its pure logic, so the logic lives in a pyo3-free crate and
the binding crate stays test-free.

Related constraint: cargo permits only **one pyo3 version per dependency graph**
(pyo3 has `links = "python"`). deltalite's pyarrow ingest uses arrow 58's
`pyarrow` feature (arrow major fixed by `deltalake` 0.32), which requires
pyo3 0.28 — so `rust/hogql/parser` was migrated from pyo3 0.22 to 0.28 to share
the workspace, and the two must bump pyo3 in lockstep from here on.

`deltalite-core` pins `deltalake = "=0.32.4"` — the newest *published*
crates.io release, deliberately NOT "the same delta-rs as the Python package"
(that tree is unbuildable as published: it pins a moving git branch and ships
no lockfile — see the comment in `core/Cargo.toml`). The parity suite, not
version equality, is the compatibility check; every bump of either side must
keep it green.

## Building locally

```bash
# Editable install of the extension into the active venv:
uv pip install -e rust/deltalite/python

# Or via maturin directly (faster incremental):
maturin develop --release --manifest-path rust/deltalite/python/Cargo.toml

# Sanity check
python -c "import deltalite; print(deltalite.DeltaLiteTable)"

# Rust unit tests / lints (workspace tooling covers core):
cd rust && cargo test -p deltalite-core && cargo clippy -p deltalite-core --all-targets

# Note for non-flox shells on macOS: rust/.cargo/config.toml adds -fuse-ld=lld,
# which only exists inside the flox env. Outside it, override with
#   RUSTFLAGS="--cfg tokio_unstable" cargo <cmd>
```

The Python test suite (needs `deltalake`, `pyarrow`, `duckdb`, `pytest` —
versions matching the repo's `pyproject.toml` pins):

```bash
uv venv /tmp/deltalite-venv --python 3.14
VIRTUAL_ENV=/tmp/deltalite-venv uv pip install maturin pytest \
    'deltalake==1.6.3' 'pyarrow==26.0.1' 'duckdb~=1.5.2'
VIRTUAL_ENV=/tmp/deltalite-venv /tmp/deltalite-venv/bin/python -m maturin develop \
    --release --manifest-path rust/deltalite/python/Cargo.toml
/tmp/deltalite-venv/bin/python -m pytest rust/deltalite/python/tests -q
```

CI runs exactly this in `.github/workflows/ci-deltalite-python.yml`,
path-filtered to `rust/deltalite/**`.

## How the wheel is built and consumed

Mirrors `hogql-parser-rs` (see `.github/workflows/build-hogql-parser-rs.yml`):

- maturin builds a single `cp312-abi3` wheel per platform that works on every
  Python 3.12+ (including the pinned prod 3.14). `[project] name = "deltalite"`,
  module name `deltalite`.
- When a release is cut, a `build-deltalite` workflow (to be cloned from
  `build-hogql-parser-rs.yml` at rollout time: version-bump detection on
  `rust/deltalite/python/**`, maturin-action wheel matrix for manylinux 2_28 +
  musllinux x86_64/aarch64 and macOS arm64/x86_64, publish, then a follow-up PR
  pinning `deltalite==<version>` in `pyproject.toml`) publishes it; the posthog
  image then installs it like any other wheel via `uv sync` — no Rust toolchain
  in the image.
- Version lives in BOTH `python/Cargo.toml` and `python/pyproject.toml`
  (always identical); bump both together.

Until that workflow lands, the wheel is dev-installed as above; nothing in the
Django app imports `deltalite` yet (the `DeltaTableHelper` seam is a separate,
flag-gated change).

## Operational knobs

Per-call (arguments to `DeltaLiteTable.upsert`): `max_parallel_partitions` (2),
`max_parallel_files` (4), `max_buffered_bytes` (64 MiB), `max_fetch_bytes`
(128 MiB: compressed row-group bytes readers hold before decoding), `prune_strategy`
(`probe`), `probe_concurrency` (8), `read_batch_size` (8192),
`target_file_size` (table's `delta.targetFileSize`, else delta-rs's 100 MiB),
`isolate_source_rows` (off: the batch's rows share an output file with the copied
survivors; on: they get their own files),
`max_row_group_bytes` (`None`: row groups close only at the encoder's row cap),
`max_source_bytes` (2 GiB guard), `multipart_threshold` (16 MiB) /
`multipart_part_size` (8 MiB) / `multipart_concurrency` (4 parts at once; `1`
uploads parts one after another, with the earlier 64 MiB / 16 MiB defaults),
`range_get_part_size` (8 MiB) / `range_get_concurrency` (4; `1` reads a row group
with one request), `read_ahead_row_groups` (off), `commit_max_retries` (15), `use_probe_cache`
(on: the probe decides a file whose PK hashes the process-wide probe cache holds
without reading it; see `python/README.md`, "Probe cache").

Process-global (environment, enforced on top of the per-call knobs so that
~15 concurrent upsert threads in one Temporal worker cannot multiply the
budgets): `DELTALITE_PROCESS_MAX_PARALLEL_PARTITIONS` (8),
`DELTALITE_PROCESS_MAX_PARALLEL_FILES` (16),
`DELTALITE_PROCESS_MAX_BUFFERED_BYTES` (256 MiB),
`DELTALITE_PROCESS_MAX_FETCH_BYTES` (256 MiB), `DELTALITE_MAX_SOURCE_BYTES`,
`DELTALITE_MULTIPART_THRESHOLD_BYTES`, `DELTALITE_MULTIPART_PART_SIZE_BYTES`,
`DELTALITE_MULTIPART_CONCURRENCY`, `DELTALITE_RANGE_GET_PART_SIZE_BYTES`,
`DELTALITE_RANGE_GET_CONCURRENCY`,
`DELTALITE_PROBE_CACHE_BYTES` (128 MiB, `0` off: the byte cap of the probe cache),
`DELTALITE_IO_DEADLINE_SECS` (600, `0` off: the bound on one data-file upload or ranged read),
`DELTALITE_PERMIT_WAIT_TIMEOUT_SECS` (1800, `0` off: the bound on one wait for a
process-wide budget). S3 tables also get request timeouts that the storage options
can change. `deltalite.limits_snapshot()` shows the free permits of each budget.
See `python/README.md`, "Timeouts".

Kill switches for the request savings on the log and on small files (set to `0`
to restore the earlier requests): `DELTALITE_PROBE_REFRESH`,
`DELTALITE_OPTIMISTIC_COMMIT_VERSION`, `DELTALITE_COMMIT_JSON_CACHE`,
`DELTALITE_SMALL_FILE_SINGLE_GET`. See `python/README.md`, "Log requests".

`DeltaLiteTable.compact` takes the same budget knobs plus its own (see
`python/README.md`, "Compaction"); it shares the process-global limits with
every upsert in the process.

For a rough starting point on a given pod, `python/deltalite_planner.py`
suggests knob values from concurrency + pod memory, e.g.
`python deltalite_planner.py 15 8000 --source-mb 250`.

Metrics (`metrics` crate, static labels only): `deltalite_upserts_total`
(`outcome`, `prune_strategy`, `error_kind`), `deltalite_upsert_duration_seconds`,
`deltalite_files_{added,removed,carried_over,probed,probe_cached}_total`,
`deltalite_rows_{updated,inserted,copied}_total`.

## Persisted primary-key index

The upsert matches keys only inside a partition, and the probe reads the key
column of every candidate file. When a batch touches most partitions (md5
partitioning), each upsert reads the key columns of almost the whole table. The
probe cache helps only while the process lives. The persisted index keeps the
key hashes on storage:

- **Hash.** `core/src/pkhash.rs` hashes each key tuple with XxHash64 over an
  encoding that deltalite owns (scheme 1). Golden vectors pin it. A key type
  without a stable encoding (for example a float) turns the index off for that
  table. The probe cache uses the same hash.
- **Segments.** Before its commit, an upsert or a compaction writes one segment,
  `_deltalite_pk_index/v1/<segment>.dpki`. It holds one block per partition and
  one entry per file: decoded path, size, row count, and the sorted key hashes.
  Blocks and the footer carry checksums. See `core/src/pkindex/format.rs`.
- **Discovery.** A file written with the index has a UUIDv8 file id. The id holds
  the segment id and a file counter, so the reader finds the segment from the
  path. It needs no LIST and no Delta-log change. Files from other writers keep
  v4 ids.
- **Read path.** Planning decides each candidate file from the probe cache, then
  from the index, then by a probe. An entry is used only when the path, size,
  `numRecords`, partition, hash scheme and key signature all match. Anything
  else makes the file a probe, and `deltalite_pk_index_fallback_total` records
  the reason. The index never changes which rows an upsert writes.
- **Learned entries.** When a probe reads every key of a file that has no entry,
  the upsert adds an entry for it to its own segment. So older files get indexed
  without a data rewrite. This also applies to a file whose own segment has no
  entry for it. A reader finds that entry only through the live files of the
  partition that name its segment. So when a file's own segment has no entry
  for it, the reader also reads the other live segments of that partition, one
  time each. When an upsert removes the last of
  them, it copies the entries it used from that segment for files that stay
  live into its own segment.
- **Modes.** `pk_index` is `off` (the default), `write`, `shadow` (read and
  compare, but still probe) or `on`.
- **GC.** `pk_index_gc` deletes segments that no live file names and that are
  older than a grace period. Delta vacuum skips `_`-prefixed directories, so it
  never deletes them.
- **Phase 2.** `match_across_partitions` matches on the key alone, in every
  partition, like a MERGE whose predicate leaves out the partition column. With
  the index, finding the old copies costs segment reads, not a read of every key
  column. Its commit names only the partitions it writes, so when another commit
  lands first it checks that commit itself: it plans again only when a file it
  rewrites is gone or a new file holds a key of the batch, and otherwise commits
  on the new version. It tries up to `commit_max_retries` times, then raises the
  commit conflict error.

## Pre-rollout conditions (from the spike verdict, still open)

- Verify against real AWS S3 (spike verified MinIO/SeaweedFS only).
- Gate rollout on a conditional-put startup probe: an endpoint that silently
  ignores `If-None-Match: *` loses concurrent commits with no error anywhere.
- Adopt a `vacuum(full=True)` policy where deltalite ships: lite vacuum never
  reclaims crash orphans, and a late crash orphans a whole batch's files.
- Check rollout tables for pre-existing duplicate-key batches: deltalite
  rejects duplicate source PKs that MERGE silently double-inserts.
