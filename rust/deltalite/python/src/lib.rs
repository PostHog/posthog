//! Python bindings for `deltalite-core` (imported as `deltalite`).
//!
//! Every entry point releases the GIL for the I/O-heavy work and runs it on a
//! process-wide tokio runtime. Errors surface as a typed exception hierarchy rooted at
//! `DeltaLiteError`, so the caller can branch on kind instead of sniffing error text.

use std::collections::HashMap;
use std::sync::{Arc, OnceLock};

use arrow::array::ArrayData;
use arrow::pyarrow::{FromPyArrow, ToPyArrow};
use arrow_array::{new_empty_array, Array, RecordBatch};
use arrow_schema::SchemaRef;
use deltalake::writer::RecordBatchWriter;
use deltalite_core::errors::Error;
use deltalite_core::handle::TableHandle;
use deltalite_core::limits::{Budget, ProcessLimits};
use deltalite_core::pkindex::PkIndexMode;
use deltalite_core::probecache::ProbeCache;
use deltalite_core::scd2::{KeyBucket, LateRows, Scd2UpsertOptions};
use deltalite_core::schema::import_column;
use deltalite_core::table::{open_table, table_exists, MultipartConfig};
use deltalite_core::upsert::{PruneStrategy, UpsertOptions};
use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use serde_json::Value;

create_exception!(deltalite, DeltaLiteError, PyException);
create_exception!(deltalite, DeltaLiteCommitConflictError, DeltaLiteError);
create_exception!(deltalite, DeltaLiteSchemaMismatchError, DeltaLiteError);
create_exception!(deltalite, DeltaLiteTableNotFoundError, DeltaLiteError);
create_exception!(deltalite, DeltaLiteUnsupportedTableError, DeltaLiteError);
create_exception!(deltalite, DeltaLiteSourceTooLargeError, DeltaLiteError);
create_exception!(deltalite, DeltaLiteTimeoutError, DeltaLiteError);

/// Parse a `pk_index` argument; a bad value is the caller's mistake (`ValueError`).
fn pk_index_mode(value: &str) -> PyResult<PkIndexMode> {
    value.parse::<PkIndexMode>().map_err(PyValueError::new_err)
}

/// Map a core error onto the matching Python exception class.
fn to_py_err(e: Error) -> PyErr {
    let msg = e.to_string();
    match e {
        Error::SchemaMismatch(_) => DeltaLiteSchemaMismatchError::new_err(msg),
        Error::NotFound(_) => DeltaLiteTableNotFoundError::new_err(msg),
        Error::Unsupported(_) => DeltaLiteUnsupportedTableError::new_err(msg),
        Error::Conflict(_) => DeltaLiteCommitConflictError::new_err(msg),
        Error::SourceTooLarge(_) => DeltaLiteSourceTooLargeError::new_err(msg),
        Error::Timeout(_) => DeltaLiteTimeoutError::new_err(msg),
        Error::Generic(_) => DeltaLiteError::new_err(msg),
    }
}

fn runtime() -> &'static tokio::runtime::Runtime {
    static RT: OnceLock<tokio::runtime::Runtime> = OnceLock::new();
    RT.get_or_init(|| {
        tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            // Unreachable outside of catastrophic resource exhaustion at import time;
            // there is no Python-visible fallible path to surface it on.
            .expect("failed to build tokio runtime")
    })
}

/// A column name, or a sequence of them, as a list.
fn column_names(obj: &Bound<'_, PyAny>, arg: &str) -> PyResult<Vec<String>> {
    if let Ok(name) = obj.extract::<String>() {
        return Ok(vec![name]);
    }
    obj.extract::<Vec<String>>().map_err(|_| {
        pyo3::exceptions::PyTypeError::new_err(format!(
            "{arg} must be a column name or a list of column names"
        ))
    })
}

/// Ingest a pyarrow object (`pa.Table`, `pa.RecordBatch`, `pa.RecordBatchReader`).
///
/// Deliberately imported **column by column as `ArrayData`** rather than straight to a
/// `RecordBatch`. arrow-rs asserts that a `Decimal128` value buffer is 16-byte aligned
/// while constructing the *typed* array, and buffers arriving over the C Data Interface
/// from pyarrow are only guaranteed 8-byte aligned (an Arrow IPC round-trip reliably
/// produces one) -- that assert is delta-io/delta-rs#3884, and it fires *inside* the
/// import, before any `RecordBatch` exists to repair. `ArrayData` carries untyped
/// buffers and skips the assert, giving `deltalite_core::schema::realign_array_data` a
/// chance to copy-realign first.
///
/// The table's chunks are deliberately NOT combined: `combine_chunks` copies the whole
/// source into fresh contiguous buffers, and upsert consumes multiple batches natively.
/// `to_batches()` re-chunks to aligned boundaries by zero-copy slicing, so this import
/// shares the caller's buffers instead of duplicating them.
fn read_pyarrow(obj: &Bound<'_, PyAny>) -> PyResult<(SchemaRef, Vec<RecordBatch>)> {
    let py = obj.py();
    let err = |e: PyErr| DeltaLiteError::new_err(format!("pyarrow ingest: {e}"));

    // Normalise whatever we were handed into a pa.Table.
    let mut obj = obj.clone();
    if obj.hasattr("read_all").map_err(err)? {
        obj = obj.call_method0("read_all").map_err(err)?;
    }
    if !obj.hasattr("to_batches").map_err(err)? {
        let pa = py.import("pyarrow").map_err(err)?;
        obj = pa
            .getattr("Table")
            .map_err(err)?
            .call_method1("from_batches", (vec![obj.clone()],))
            .map_err(err)?;
    }
    let table = obj;

    let schema: SchemaRef = Arc::new(
        arrow_schema::Schema::from_pyarrow_bound(&table.getattr("schema").map_err(err)?)
            .map_err(err)?,
    );

    let py_batches: Vec<Bound<'_, PyAny>> = table
        .call_method0("to_batches")
        .map_err(err)?
        .extract()
        .map_err(err)?;

    let mut batches: Vec<RecordBatch> = Vec::with_capacity(py_batches.len());
    for pyb in py_batches {
        let num_rows: usize = pyb
            .getattr("num_rows")
            .map_err(err)?
            .extract()
            .map_err(err)?;

        let mut columns: Vec<Arc<dyn Array>> = Vec::with_capacity(schema.fields().len());
        for (i, field) in schema.fields().iter().enumerate() {
            let col = pyb.call_method1("column", (i,)).map_err(err)?;
            let array: Arc<dyn Array> = if num_rows == 0 {
                new_empty_array(field.data_type())
            } else {
                let data = ArrayData::from_pyarrow_bound(&col).map_err(err)?;
                import_column(data).map_err(to_py_err)?
            };
            columns.push(array);
        }
        batches.push(
            RecordBatch::try_new(schema.clone(), columns)
                .map_err(|e| DeltaLiteError::new_err(format!("assembling imported batch: {e}")))?,
        );
    }

    if batches.is_empty() {
        // A zero-chunk table produces no batches; keep the empty-source path alive
        // (an empty upsert must still land a tagged commit).
        batches.push(RecordBatch::new_empty(schema.clone()));
    }

    Ok((schema, batches))
}

/// Counters describing what one `upsert` did.
#[pyclass(module = "deltalite", skip_from_py_object)]
#[derive(Clone, Debug, Default)]
pub struct UpsertStats {
    #[pyo3(get)]
    pub version: i64,
    #[pyo3(get)]
    pub partitions_touched: usize,
    /// Partitions rewritten only to remove rows whose key moved to another partition
    /// (`match_across_partitions`).
    #[pyo3(get)]
    pub partitions_matched_only: usize,
    #[pyo3(get)]
    pub files_removed: usize,
    #[pyo3(get)]
    pub files_added: usize,
    #[pyo3(get)]
    pub files_carried_over: usize,
    #[pyo3(get)]
    pub files_probed: usize,
    #[pyo3(get)]
    pub files_probe_cached: usize,
    #[pyo3(get)]
    pub rows_updated: usize,
    #[pyo3(get)]
    pub rows_inserted: usize,
    #[pyo3(get)]
    pub rows_older_than_main: usize,
    #[pyo3(get)]
    pub rows_copied: usize,
    #[pyo3(get)]
    pub source_rows: usize,
    #[pyo3(get)]
    pub null_pk_rows: usize,
    #[pyo3(get)]
    pub plan_ms: u64,
    #[pyo3(get)]
    pub rewrite_ms: u64,
    #[pyo3(get)]
    pub probe_ms: u64,
    #[pyo3(get)]
    pub commit_ms: u64,
    #[pyo3(get)]
    pub columns_relaxed: usize,
    #[pyo3(get)]
    pub open_ms: u64,
    #[pyo3(get)]
    pub initial_open_ms: u64,
    #[pyo3(get)]
    pub ingest_ms: u64,
    #[pyo3(get)]
    pub relax_ms: u64,
    #[pyo3(get)]
    pub maintenance_ms: u64,
    #[pyo3(get)]
    pub files_index_hit: usize,
    #[pyo3(get)]
    pub files_index_skipped: usize,
    #[pyo3(get)]
    pub files_index_unknown: usize,
    #[pyo3(get)]
    pub pk_index_segments_read: usize,
    #[pyo3(get)]
    pub pk_index_requests: usize,
    #[pyo3(get)]
    pub pk_index_bytes_read: u64,
    #[pyo3(get)]
    pub pk_index_read_ms: u64,
    #[pyo3(get)]
    pub pk_index_entries_written: usize,
    #[pyo3(get)]
    pub pk_index_learned_entries: usize,
    #[pyo3(get)]
    pub pk_index_segment_bytes: usize,
    #[pyo3(get)]
    pub pk_index_write_ms: u64,
    #[pyo3(get)]
    pub pk_index_write_failed: bool,
    #[pyo3(get)]
    pub pk_index_shadow_false_negatives: usize,
    #[pyo3(get)]
    pub pk_index_shadow_false_positives: usize,
    /// Why files were probed or written without an index entry, by reason.
    #[pyo3(get)]
    pub pk_index_fallbacks: HashMap<String, usize>,
}

#[pymethods]
impl UpsertStats {
    fn __repr__(&self) -> String {
        format!(
            "UpsertStats(version={}, partitions_touched={}, files_added={}, files_removed={}, \
             files_carried_over={}, files_probed={}, files_probe_cached={}, rows_updated={}, \
             rows_inserted={}, rows_copied={}, files_index_hit={}, files_index_skipped={}, \
             files_index_unknown={}, pk_index_segments_read={}, pk_index_entries_written={}, \
             pk_index_learned_entries={}, pk_index_write_failed={}, \
             pk_index_shadow_false_negatives={})",
            self.version,
            self.partitions_touched,
            self.files_added,
            self.files_removed,
            self.files_carried_over,
            self.files_probed,
            self.files_probe_cached,
            self.rows_updated,
            self.rows_inserted,
            self.rows_copied,
            self.files_index_hit,
            self.files_index_skipped,
            self.files_index_unknown,
            self.pk_index_segments_read,
            self.pk_index_entries_written,
            self.pk_index_learned_entries,
            if self.pk_index_write_failed {
                "True"
            } else {
                "False"
            },
            self.pk_index_shadow_false_negatives
        )
    }
}

impl From<deltalite_core::upsert::UpsertStats> for UpsertStats {
    fn from(s: deltalite_core::upsert::UpsertStats) -> Self {
        Self {
            version: s.version,
            partitions_touched: s.partitions_touched,
            partitions_matched_only: s.partitions_matched_only,
            files_removed: s.files_removed,
            files_added: s.files_added,
            files_carried_over: s.files_carried_over,
            files_probed: s.files_probed,
            files_probe_cached: s.files_probe_cached,
            rows_updated: s.rows_updated,
            rows_inserted: s.rows_inserted,
            rows_older_than_main: s.rows_older_than_main,
            rows_copied: s.rows_copied,
            source_rows: s.source_rows,
            null_pk_rows: s.null_pk_rows,
            plan_ms: s.plan_ms,
            rewrite_ms: s.rewrite_ms,
            probe_ms: s.probe_ms,
            commit_ms: s.commit_ms,
            columns_relaxed: s.columns_relaxed,
            open_ms: s.open_ms,
            initial_open_ms: s.initial_open_ms,
            ingest_ms: s.ingest_ms,
            relax_ms: s.relax_ms,
            maintenance_ms: s.maintenance_ms,
            files_index_hit: s.files_index_hit,
            files_index_skipped: s.files_index_skipped,
            files_index_unknown: s.files_index_unknown,
            pk_index_segments_read: s.pk_index_segments_read,
            pk_index_requests: s.pk_index_requests,
            pk_index_bytes_read: s.pk_index_bytes_read,
            pk_index_read_ms: s.pk_index_read_ms,
            pk_index_entries_written: s.pk_index_entries_written,
            pk_index_learned_entries: s.pk_index_learned_entries,
            pk_index_segment_bytes: s.pk_index_segment_bytes,
            pk_index_write_ms: s.pk_index_write_ms,
            pk_index_write_failed: s.pk_index_write_failed,
            pk_index_shadow_false_negatives: s.pk_index_shadow_false_negatives,
            pk_index_shadow_false_positives: s.pk_index_shadow_false_positives,
            pk_index_fallbacks: s
                .pk_index_fallbacks
                .into_iter()
                .map(|(reason, n)| (reason.to_string(), n))
                .collect(),
        }
    }
}

/// Counters describing what one `scd2_upsert` did.
#[pyclass(module = "deltalite", skip_from_py_object)]
#[derive(Clone, Debug, Default)]
pub struct Scd2UpsertStats {
    #[pyo3(get)]
    pub version: i64,
    #[pyo3(get)]
    pub committed: bool,
    #[pyo3(get)]
    pub rows_in: usize,
    #[pyo3(get)]
    pub rows_deduped: usize,
    #[pyo3(get)]
    pub rows_reread: usize,
    #[pyo3(get)]
    pub rows_backwards: usize,
    #[pyo3(get)]
    pub rows_late: usize,
    #[pyo3(get)]
    pub versions_split: usize,
    #[pyo3(get)]
    pub rows_redelivered: usize,
    #[pyo3(get)]
    pub rows_order_mismatch: usize,
    #[pyo3(get)]
    pub rows_unchanged: usize,
    #[pyo3(get)]
    pub versions_opened: usize,
    #[pyo3(get)]
    pub versions_closed: usize,
    #[pyo3(get)]
    pub chain_rows_closed: usize,
    #[pyo3(get)]
    pub rows_copied: usize,
    #[pyo3(get)]
    pub files_removed: usize,
    #[pyo3(get)]
    pub files_added: usize,
    #[pyo3(get)]
    pub files_carried_over: usize,
    #[pyo3(get)]
    pub files_probed: usize,
    #[pyo3(get)]
    pub bytes_read: u64,
    #[pyo3(get)]
    pub bytes_written: u64,
    #[pyo3(get)]
    pub plan_ms: u64,
    #[pyo3(get)]
    pub probe_ms: u64,
    #[pyo3(get)]
    pub rewrite_ms: u64,
    #[pyo3(get)]
    pub commit_ms: u64,
    #[pyo3(get)]
    pub columns_relaxed: usize,
    #[pyo3(get)]
    pub open_ms: u64,
    #[pyo3(get)]
    pub initial_open_ms: u64,
    #[pyo3(get)]
    pub ingest_ms: u64,
    #[pyo3(get)]
    pub relax_ms: u64,
    #[pyo3(get)]
    pub maintenance_ms: u64,
}

#[pymethods]
impl Scd2UpsertStats {
    fn __repr__(&self) -> String {
        format!(
            "Scd2UpsertStats(version={}, committed={}, rows_in={}, rows_deduped={}, \
             rows_reread={}, rows_backwards={}, rows_late={}, versions_split={}, \
             rows_redelivered={}, versions_opened={}, versions_closed={}, \
             chain_rows_closed={}, files_added={}, files_removed={})",
            self.version,
            self.committed,
            self.rows_in,
            self.rows_deduped,
            self.rows_reread,
            self.rows_backwards,
            self.rows_late,
            self.versions_split,
            self.rows_redelivered,
            self.versions_opened,
            self.versions_closed,
            self.chain_rows_closed,
            self.files_added,
            self.files_removed
        )
    }
}

impl From<deltalite_core::scd2::Scd2UpsertStats> for Scd2UpsertStats {
    fn from(s: deltalite_core::scd2::Scd2UpsertStats) -> Self {
        Self {
            version: s.version,
            committed: s.committed,
            rows_in: s.rows_in,
            rows_deduped: s.rows_deduped,
            rows_reread: s.rows_reread,
            rows_backwards: s.rows_backwards,
            rows_late: s.rows_late,
            versions_split: s.versions_split,
            rows_redelivered: s.rows_redelivered,
            rows_order_mismatch: s.rows_order_mismatch,
            rows_unchanged: s.rows_unchanged,
            versions_opened: s.versions_opened,
            versions_closed: s.versions_closed,
            chain_rows_closed: s.chain_rows_closed,
            rows_copied: s.rows_copied,
            files_removed: s.files_removed,
            files_added: s.files_added,
            files_carried_over: s.files_carried_over,
            files_probed: s.files_probed,
            bytes_read: s.bytes_read,
            bytes_written: s.bytes_written,
            plan_ms: s.plan_ms,
            probe_ms: s.probe_ms,
            rewrite_ms: s.rewrite_ms,
            commit_ms: s.commit_ms,
            columns_relaxed: s.columns_relaxed,
            open_ms: s.open_ms,
            initial_open_ms: s.initial_open_ms,
            ingest_ms: s.ingest_ms,
            relax_ms: s.relax_ms,
            maintenance_ms: s.maintenance_ms,
        }
    }
}

#[pyclass(module = "deltalite", skip_from_py_object)]
#[derive(Clone, Debug, Default)]
pub struct Scd2CloseMissingKeysStats {
    #[pyo3(get)]
    pub version: i64,
    #[pyo3(get)]
    pub committed: bool,
    #[pyo3(get)]
    pub source_keys: usize,
    #[pyo3(get)]
    pub rows_closed: usize,
    #[pyo3(get)]
    pub rows_copied: usize,
    #[pyo3(get)]
    pub files_probed: usize,
    #[pyo3(get)]
    pub files_removed: usize,
    #[pyo3(get)]
    pub files_added: usize,
    #[pyo3(get)]
    pub bytes_read: u64,
    #[pyo3(get)]
    pub bytes_written: u64,
    #[pyo3(get)]
    pub probe_ms: u64,
    #[pyo3(get)]
    pub rewrite_ms: u64,
    #[pyo3(get)]
    pub commit_ms: u64,
    #[pyo3(get)]
    pub maintenance_ms: u64,
}

#[pymethods]
impl Scd2CloseMissingKeysStats {
    fn __repr__(&self) -> String {
        format!(
            "Scd2CloseMissingKeysStats(version={}, committed={}, source_keys={}, rows_closed={}, \
             files_added={}, files_removed={})",
            self.version,
            self.committed,
            self.source_keys,
            self.rows_closed,
            self.files_added,
            self.files_removed
        )
    }
}

impl From<deltalite_core::scd2::Scd2CloseMissingKeysStats> for Scd2CloseMissingKeysStats {
    fn from(s: deltalite_core::scd2::Scd2CloseMissingKeysStats) -> Self {
        Self {
            version: s.version,
            committed: s.committed,
            source_keys: s.source_keys,
            rows_closed: s.rows_closed,
            rows_copied: s.rows_copied,
            files_probed: s.files_probed,
            files_removed: s.files_removed,
            files_added: s.files_added,
            bytes_read: s.bytes_read,
            bytes_written: s.bytes_written,
            probe_ms: s.probe_ms,
            rewrite_ms: s.rewrite_ms,
            commit_ms: s.commit_ms,
            maintenance_ms: s.maintenance_ms,
        }
    }
}

/// A handle on a Delta table for deltalite writes, plus snapshot reads (version, table
/// id, schema, live files) served from the loaded state so a writer does not need a
/// second delta-rs `DeltaTable` open for them. `history` is the one read that goes back
/// to the log.
#[pyclass(module = "deltalite")]
pub struct DeltaLiteTable {
    handle: TableHandle,
}

#[pymethods]
impl DeltaLiteTable {
    /// Open an existing Delta table.
    #[staticmethod]
    #[pyo3(signature = (uri, storage_options = None))]
    fn open(
        py: Python<'_>,
        uri: String,
        storage_options: Option<HashMap<String, String>>,
    ) -> PyResult<Self> {
        let so = storage_options.unwrap_or_default();
        let handle = py
            .detach(|| runtime().block_on(TableHandle::open(uri, so)))
            .map_err(to_py_err)?;
        Ok(Self { handle })
    }

    /// Whether `uri` points at a loadable Delta table.
    #[staticmethod]
    #[pyo3(signature = (uri, storage_options = None))]
    fn is_deltatable(
        py: Python<'_>,
        uri: String,
        storage_options: Option<HashMap<String, String>>,
    ) -> PyResult<bool> {
        let so = storage_options.unwrap_or_default();
        Ok(py
            .detach(|| runtime().block_on(open_table(&uri, so)))
            .is_ok())
    }

    /// `deltalake.DeltaTable.is_deltatable`'s check. Unlike `is_deltatable`, storage errors
    /// raise: a caller that reads "no table" can create a new table over an existing one.
    #[staticmethod]
    #[pyo3(signature = (uri, storage_options = None))]
    fn table_exists(
        py: Python<'_>,
        uri: String,
        storage_options: Option<HashMap<String, String>>,
    ) -> PyResult<bool> {
        let so = storage_options.unwrap_or_default();
        py.detach(|| runtime().block_on(table_exists(&uri, so)))
            .map_err(to_py_err)
    }

    /// The table version this handle currently observes (-1 before any load).
    fn version(&self) -> i64 {
        self.handle.version()
    }

    /// The table id from the snapshot's metadata action.
    fn table_id(&self) -> PyResult<String> {
        self.handle.table_id().map_err(to_py_err)
    }

    /// The table configuration (`delta.*` properties and custom keys).
    fn configuration(&self) -> PyResult<HashMap<String, String>> {
        self.handle.configuration().map_err(to_py_err)
    }

    /// The Delta schema of the loaded snapshot as a JSON string, in the form
    /// `deltalake.DeltaTable.schema().to_json()` returns.
    fn schema_json(&self) -> PyResult<String> {
        self.handle.schema_json().map_err(to_py_err)
    }

    /// Number of live data files in the loaded snapshot.
    fn num_files(&self) -> PyResult<usize> {
        self.handle.num_files().map_err(to_py_err)
    }

    /// The live data files of the loaded snapshot, one dict per file with `path`
    /// (relative to the table root), `size`, `modification_time` (epoch ms) and
    /// `partition_values` (`dict[str, str | None]`, empty when unpartitioned).
    fn files(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let out = PyList::empty(py);
        for file in self.handle.files().map_err(to_py_err)? {
            let d = PyDict::new(py);
            d.set_item("path", file.path)?;
            d.set_item("size", file.size)?;
            d.set_item("modification_time", file.modification_time)?;
            d.set_item("partition_values", file.partition_values)?;
            out.append(d)?;
        }
        Ok(out.into())
    }

    /// Re-read the log so this handle observes commits made elsewhere. Incremental --
    /// only commits newer than the loaded version are read -- with a full re-open
    /// fallback when the log is not reachable forward from the loaded state.
    fn reload(&mut self, py: Python<'_>) -> PyResult<()> {
        let handle = &mut self.handle;
        py.detach(|| runtime().block_on(handle.refresh()))
            .map_err(to_py_err)?;
        Ok(())
    }

    /// The table's Arrow schema, as the write path will expect it.
    fn schema_arrow(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let schema = RecordBatchWriter::for_table(self.handle.table())
            .map_err(|e| to_py_err(Error::from(e)))?
            .arrow_schema();
        Ok(schema.to_pyarrow(py)?.into())
    }

    /// The table's partition columns (possibly empty).
    fn partition_columns(&self) -> PyResult<Vec<String>> {
        let snapshot = self
            .handle
            .table()
            .snapshot()
            .map_err(|e| to_py_err(e.into()))?;
        Ok(snapshot.metadata().partition_columns().to_vec())
    }

    /// URIs of the live data files.
    fn file_uris(&self) -> PyResult<Vec<String>> {
        Ok(self
            .handle
            .table()
            .get_file_uris()
            .map_err(|e| to_py_err(e.into()))?
            .collect::<Vec<_>>())
    }

    /// The core replacement for `DeltaTable.merge(...).when_matched_update_all()
    /// .when_not_matched_insert_all().execute()`.
    ///
    /// `prune_strategy` selects how the rewrite set is chosen per partition:
    /// - `"none"`: rewrite every live file.
    /// - `"stats"`: skip files whose Add-action stats prove no match (min/max on the
    ///   first PK column, all-NULL PK columns).
    /// - `"probe"` (default): stats first, then read only the PK column(s) of each
    ///   surviving file and skip those that contain no matched row. Exact, like MERGE.
    ///
    /// When `prune_strategy` is not given, `skip_unmatched_files=False` maps to
    /// `"none"` and the default `True` maps to `"probe"`.
    ///
    /// `max_source_bytes` guards against oversized batches (resident source + estimated
    /// PK set); `0` disables the guard, `None` uses `DELTALITE_MAX_SOURCE_BYTES` or the
    /// built-in 2 GiB default. `multipart_threshold` / `multipart_part_size` control
    /// multipart upload of output files (`0` threshold disables), and
    /// `multipart_concurrency` sets how many parts upload at once. A ranged read of a
    /// data file larger than `range_get_part_size` is split into requests of that size,
    /// `range_get_concurrency` at once. A concurrency of `1` turns either off; see the
    /// README for the defaults and environment variables.
    ///
    /// `read_ahead_row_groups=True` reads the next row group of a file while the
    /// current one decodes. A reader then holds up to two row groups from the fetch
    /// budget. Off by default.
    ///
    /// `max_fetch_bytes` caps the compressed row-group bytes this call's file readers
    /// hold between fetching and decoding (`DELTALITE_PROCESS_MAX_FETCH_BYTES` caps it
    /// per process). A row group larger than the cap still runs, alone.
    ///
    /// `isolate_source_rows=True` writes the batch's rows to their own output files
    /// instead of the file that receives the copied survivors, so a later batch that
    /// touches the same rows does not copy those survivors again. Off by default.
    ///
    /// `max_row_group_bytes` closes an output row group once its encoded bytes reach the
    /// value, so a later reader fetches less per row group. `None` (the default) closes
    /// row groups only at the encoder's row cap.
    ///
    /// `use_probe_cache=False` makes the probe read every candidate file from storage
    /// instead of using the process-wide probe cache (see `set_probe_cache_max_bytes`).
    ///
    /// `pk_index` is the persisted primary-key index mode: `"off"` (the default),
    /// `"write"`, `"shadow"` or `"on"`. `pk_index_read_concurrency` caps the index
    /// segments read at once.
    ///
    /// `match_across_partitions=True` makes the primary key alone the row identity: a
    /// source row replaces a stored row with the same key in any partition and is
    /// written to its own partition. It does not support `order_column`.
    #[pyo3(signature = (
        data,
        primary_keys,
        partition_key = None,
        *,
        commit_metadata = None,
        max_parallel_partitions = 2,
        max_parallel_files = 4,
        max_buffered_bytes = 67108864,
        max_fetch_bytes = 134217728,
        skip_unmatched_files = true,
        prune_strategy = None,
        probe_concurrency = 8,
        commit_max_retries = 15,
        read_batch_size = 8192,
        target_file_size = None,
        isolate_source_rows = false,
        max_row_group_bytes = None,
        max_source_bytes = None,
        multipart_threshold = None,
        multipart_part_size = None,
        multipart_concurrency = None,
        range_get_part_size = None,
        range_get_concurrency = None,
        read_ahead_row_groups = false,
        use_probe_cache = true,
        order_column = None,
        pk_index = "off",
        pk_index_read_concurrency = 16,
        match_across_partitions = false,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn upsert(
        &mut self,
        py: Python<'_>,
        data: &Bound<'_, PyAny>,
        primary_keys: Vec<String>,
        partition_key: Option<String>,
        commit_metadata: Option<HashMap<String, String>>,
        max_parallel_partitions: usize,
        max_parallel_files: usize,
        max_buffered_bytes: usize,
        max_fetch_bytes: usize,
        skip_unmatched_files: bool,
        prune_strategy: Option<String>,
        probe_concurrency: usize,
        commit_max_retries: usize,
        read_batch_size: usize,
        target_file_size: Option<usize>,
        isolate_source_rows: bool,
        max_row_group_bytes: Option<usize>,
        max_source_bytes: Option<usize>,
        multipart_threshold: Option<usize>,
        multipart_part_size: Option<usize>,
        multipart_concurrency: Option<usize>,
        range_get_part_size: Option<usize>,
        range_get_concurrency: Option<usize>,
        read_ahead_row_groups: bool,
        use_probe_cache: bool,
        order_column: Option<&Bound<'_, PyAny>>,
        pk_index: &str,
        pk_index_read_concurrency: usize,
        match_across_partitions: bool,
    ) -> PyResult<UpsertStats> {
        let pk_index = pk_index_mode(pk_index)?;
        let order_columns = match order_column {
            Some(c) => column_names(c, "order_column")?,
            None => Vec::new(),
        };
        // Import while holding the GIL (it reads a Python object), then release it for
        // all the I/O.
        let ingest_started = std::time::Instant::now();
        let (schema, batches) = read_pyarrow(data)?;
        let ingest_ms = ingest_started.elapsed().as_millis() as u64;

        let prune_strategy = match prune_strategy.as_deref() {
            Some(s) => s.parse::<PruneStrategy>().map_err(to_py_err)?,
            None if skip_unmatched_files => PruneStrategy::Probe,
            None => PruneStrategy::None,
        };

        let opts = UpsertOptions {
            primary_keys,
            partition_key,
            commit_metadata: commit_metadata.map(|m| {
                m.into_iter()
                    .map(|(k, v)| (k, Value::String(v)))
                    .collect::<HashMap<String, Value>>()
            }),
            max_parallel_partitions,
            prune_strategy,
            probe_concurrency,
            max_parallel_files,
            max_buffered_bytes,
            max_fetch_bytes,
            read_ahead_row_groups,
            commit_max_retries,
            read_batch_size,
            target_file_size,
            isolate_source_rows,
            max_row_group_bytes,
            max_source_bytes,
            // Shared with every other concurrent upsert in this process, so the
            // process-level memory bound holds regardless of thread count.
            limits: ProcessLimits::global().clone(),
            probe_cache: use_probe_cache.then(|| ProbeCache::global().clone()),
            order_columns,
            pk_index,
            pk_index_read_concurrency: pk_index_read_concurrency.max(1),
            match_across_partitions,
        };
        let multipart = MultipartConfig::resolve(
            multipart_threshold,
            multipart_part_size,
            multipart_concurrency,
            range_get_part_size,
            range_get_concurrency,
        );

        // Conflict retries, snapshot refreshes and the post-commit reload all live in
        // `TableHandle::upsert` (shared with the Rust benchmarks); the handle refreshes
        // incrementally instead of re-replaying the whole log per attempt.
        let handle = &mut self.handle;
        let stats = py
            .detach(|| runtime().block_on(handle.upsert(batches, schema, opts, multipart)))
            .map_err(to_py_err)?;

        let mut stats: UpsertStats = stats.into();
        stats.ingest_ms = ingest_ms;
        Ok(stats)
    }

    /// Apply a batch of versions to an SCD2 table in one data commit. See the
    /// README's "SCD2 upsert" section for the rules, refusals and knobs.
    /// `max_parallel_partitions` is accepted and has no effect.
    #[pyo3(signature = (
        data,
        key_columns,
        order_column,
        valid_from_column,
        valid_to_column,
        partition_column,
        current_partition,
        tie_break_column,
        *,
        commit_metadata = None,
        max_parallel_partitions = 1,
        max_parallel_files = 4,
        max_buffered_bytes = 67108864,
        max_fetch_bytes = 134217728,
        probe_concurrency = 8,
        read_batch_size = 8192,
        target_file_size = None,
        max_row_group_bytes = None,
        max_source_bytes = None,
        multipart_threshold = None,
        multipart_part_size = None,
        multipart_concurrency = None,
        range_get_part_size = None,
        range_get_concurrency = None,
        read_ahead_row_groups = false,
        late_rows = "drop",
        dedupe_column = None,
        skip_unchanged = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn scd2_upsert(
        &mut self,
        py: Python<'_>,
        data: &Bound<'_, PyAny>,
        key_columns: Vec<String>,
        order_column: &Bound<'_, PyAny>,
        valid_from_column: String,
        valid_to_column: String,
        partition_column: String,
        current_partition: String,
        tie_break_column: String,
        commit_metadata: Option<HashMap<String, String>>,
        max_parallel_partitions: usize,
        max_parallel_files: usize,
        max_buffered_bytes: usize,
        max_fetch_bytes: usize,
        probe_concurrency: usize,
        read_batch_size: usize,
        target_file_size: Option<usize>,
        max_row_group_bytes: Option<usize>,
        max_source_bytes: Option<usize>,
        multipart_threshold: Option<usize>,
        multipart_part_size: Option<usize>,
        multipart_concurrency: Option<usize>,
        range_get_part_size: Option<usize>,
        range_get_concurrency: Option<usize>,
        read_ahead_row_groups: bool,
        late_rows: &str,
        dedupe_column: Option<String>,
        skip_unchanged: Option<Vec<String>>,
    ) -> PyResult<Scd2UpsertStats> {
        let _ = max_parallel_partitions;
        let order_columns = column_names(order_column, "order_column")?;
        let late_rows = late_rows.parse::<LateRows>().map_err(to_py_err)?;
        let ingest_started = std::time::Instant::now();
        let (schema, batches) = read_pyarrow(data)?;
        let ingest_ms = ingest_started.elapsed().as_millis() as u64;

        let opts = Scd2UpsertOptions {
            key_columns,
            order_columns,
            valid_from_column,
            valid_to_column,
            partition_column,
            current_partition,
            tie_break_column,
            late_rows,
            dedupe_column,
            skip_unchanged,
            commit_metadata: commit_metadata.map(|m| {
                m.into_iter()
                    .map(|(k, v)| (k, Value::String(v)))
                    .collect::<HashMap<String, Value>>()
            }),
            probe_concurrency,
            max_parallel_files,
            max_buffered_bytes,
            max_fetch_bytes,
            read_ahead_row_groups,
            read_batch_size,
            target_file_size,
            max_row_group_bytes,
            max_source_bytes,
            limits: ProcessLimits::global().clone(),
        };
        let multipart = MultipartConfig::resolve(
            multipart_threshold,
            multipart_part_size,
            multipart_concurrency,
            range_get_part_size,
            range_get_concurrency,
        );
        let handle = &mut self.handle;
        let stats = py
            .detach(|| runtime().block_on(handle.scd2_upsert(batches, schema, opts, multipart)))
            .map_err(to_py_err)?;
        let mut stats: Scd2UpsertStats = stats.into();
        stats.ingest_ms = ingest_ms;
        Ok(stats)
    }

    #[pyo3(signature = (
        source_keys,
        key_columns,
        valid_from_column,
        valid_to_column,
        partition_column,
        current_partition,
        close_at,
        *,
        bucket = None,
        n_buckets = None,
        commit_metadata = None,
        max_parallel_files = 4,
        max_buffered_bytes = 67108864,
        max_fetch_bytes = 134217728,
        probe_concurrency = 8,
        read_batch_size = 8192,
        target_file_size = None,
        max_row_group_bytes = None,
        max_source_bytes = None,
        multipart_threshold = None,
        multipart_part_size = None,
        multipart_concurrency = None,
        range_get_part_size = None,
        range_get_concurrency = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn scd2_close_missing_keys(
        &mut self,
        py: Python<'_>,
        source_keys: &Bound<'_, PyAny>,
        key_columns: Vec<String>,
        valid_from_column: String,
        valid_to_column: String,
        partition_column: String,
        current_partition: String,
        close_at: &Bound<'_, PyAny>,
        bucket: Option<u32>,
        n_buckets: Option<u32>,
        commit_metadata: Option<HashMap<String, String>>,
        max_parallel_files: usize,
        max_buffered_bytes: usize,
        max_fetch_bytes: usize,
        probe_concurrency: usize,
        read_batch_size: usize,
        target_file_size: Option<usize>,
        max_row_group_bytes: Option<usize>,
        max_source_bytes: Option<usize>,
        multipart_threshold: Option<usize>,
        multipart_part_size: Option<usize>,
        multipart_concurrency: Option<usize>,
        range_get_part_size: Option<usize>,
        range_get_concurrency: Option<usize>,
    ) -> PyResult<Scd2CloseMissingKeysStats> {
        let bucket = match (bucket, n_buckets) {
            (None, None) => None,
            (Some(bucket), Some(n_buckets)) => Some(KeyBucket { bucket, n_buckets }),
            _ => {
                return Err(DeltaLiteError::new_err(
                    "bucket and n_buckets must be given together",
                ))
            }
        };
        let (_, batches) = read_pyarrow(source_keys)?;
        let close_at = py
            .import("pyarrow")?
            .call_method1("array", (vec![close_at.clone()],))?;
        let close_at = arrow_array::make_array(ArrayData::from_pyarrow_bound(&close_at)?);

        let opts = Scd2UpsertOptions {
            key_columns,
            valid_from_column,
            valid_to_column,
            partition_column,
            current_partition,
            commit_metadata: commit_metadata.map(|m| {
                m.into_iter()
                    .map(|(k, v)| (k, Value::String(v)))
                    .collect::<HashMap<String, Value>>()
            }),
            probe_concurrency,
            max_parallel_files,
            max_buffered_bytes,
            max_fetch_bytes,
            read_batch_size,
            target_file_size,
            max_row_group_bytes,
            max_source_bytes,
            limits: ProcessLimits::global().clone(),
            ..Default::default()
        };
        let multipart = MultipartConfig::resolve(
            multipart_threshold,
            multipart_part_size,
            multipart_concurrency,
            range_get_part_size,
            range_get_concurrency,
        );
        let handle = &mut self.handle;
        let stats = py
            .detach(|| {
                runtime().block_on(
                    handle.scd2_close_missing_keys(batches, close_at, bucket, opts, multipart),
                )
            })
            .map_err(to_py_err)?;
        Ok(stats.into())
    }

    /// A null-safe bucket id in `0..n` (`pyarrow.UInt32Array`) for every row of `data`,
    /// from `key_columns` cast to this table's types. See the README.
    fn key_buckets(
        &mut self,
        py: Python<'_>,
        data: &Bound<'_, PyAny>,
        key_columns: Vec<String>,
        n: u32,
    ) -> PyResult<Py<PyAny>> {
        let (_, batches) = read_pyarrow(data)?;
        let handle = &mut self.handle;
        let buckets = py
            .detach(|| handle.key_buckets(&batches, &key_columns, n))
            .map_err(to_py_err)?;
        Ok(buckets.to_data().to_pyarrow(py)?.unbind())
    }

    /// Compact small files the way `DeltaTable.optimize.compact` does, streaming each bin
    /// one file and one byte-bounded batch at a time (see `deltalite_core::compact`).
    ///
    /// Bins are planned from the loaded log with no storage reads. A partition is
    /// rewritten when its bins remove at least `min_partition_removable_files` more files
    /// than they write (`1` = every partition with two neighbouring small files, as
    /// delta-rs does). `partitions` limits the plan to those partition values.
    /// `dry_run=True` only plans. `slot_budget_bytes` fits the decode and fetch budgets
    /// and the in-flight output files into one memory slot by lowering
    /// `max_parallel_bins`. Every bin lands in one OPTIMIZE commit unless
    /// `max_bins_per_commit` is set. A concurrent commit that removed a file of a bin
    /// drops that bin; its partition is planned again up to `max_replan_rounds` times.
    ///
    /// Returns a dict of deltalite stats plus the count keys delta-rs's `optimize` returns
    /// (`numFilesAdded`, `numFilesRemoved`, `partitionsOptimized`, `numBatches`,
    /// `totalConsideredFiles`, `totalFilesSkipped`).
    ///
    /// With `primary_keys` and a `pk_index` mode other than `"off"`, every bin writes a
    /// primary-key index segment for its output files.
    #[pyo3(signature = (
        *,
        target_file_size = None,
        max_parallel_bins = 2,
        slot_budget_bytes = None,
        max_buffered_bytes = 67108864,
        max_fetch_bytes = 134217728,
        read_batch_size = 8192,
        decode_batch_bytes = 4194304,
        max_decoded_file_bytes = 1073741824,
        max_row_group_decoded_bytes = 134217728,
        partitions = None,
        min_partition_removable_files = 1,
        max_bins_per_commit = None,
        max_replan_rounds = 1,
        commit_max_retries = 15,
        commit_metadata = None,
        dry_run = false,
        multipart_threshold = None,
        multipart_part_size = None,
        multipart_concurrency = None,
        range_get_part_size = None,
        range_get_concurrency = None,
        primary_keys = None,
        pk_index = "off",
    ))]
    #[allow(clippy::too_many_arguments)]
    fn compact(
        &mut self,
        py: Python<'_>,
        target_file_size: Option<usize>,
        max_parallel_bins: usize,
        slot_budget_bytes: Option<usize>,
        max_buffered_bytes: usize,
        max_fetch_bytes: usize,
        read_batch_size: usize,
        decode_batch_bytes: usize,
        max_decoded_file_bytes: usize,
        max_row_group_decoded_bytes: usize,
        partitions: Option<Vec<String>>,
        min_partition_removable_files: usize,
        max_bins_per_commit: Option<usize>,
        max_replan_rounds: usize,
        commit_max_retries: usize,
        commit_metadata: Option<HashMap<String, String>>,
        dry_run: bool,
        multipart_threshold: Option<usize>,
        multipart_part_size: Option<usize>,
        multipart_concurrency: Option<usize>,
        range_get_part_size: Option<usize>,
        range_get_concurrency: Option<usize>,
        primary_keys: Option<Vec<String>>,
        pk_index: &str,
    ) -> PyResult<Py<PyAny>> {
        let pk_index = pk_index_mode(pk_index)?;
        let opts = deltalite_core::CompactOptions {
            target_file_size,
            max_parallel_bins,
            slot_budget_bytes,
            max_buffered_bytes,
            max_fetch_bytes,
            read_batch_size,
            decode_batch_bytes,
            max_decoded_file_bytes,
            max_row_group_decoded_bytes,
            partitions,
            min_partition_removable_files,
            max_bins_per_commit,
            max_replan_rounds,
            commit_max_retries,
            commit_metadata: commit_metadata.map(|m| {
                m.into_iter()
                    .map(|(k, v)| (k, Value::String(v)))
                    .collect::<HashMap<String, Value>>()
            }),
            dry_run,
            limits: ProcessLimits::global().clone(),
            primary_keys: primary_keys.unwrap_or_default(),
            pk_index,
            probe_cache: Some(ProbeCache::global().clone()),
        };
        let multipart = MultipartConfig::resolve(
            multipart_threshold,
            multipart_part_size,
            multipart_concurrency,
            range_get_part_size,
            range_get_concurrency,
        );
        let handle = &mut self.handle;
        let s = py
            .detach(|| runtime().block_on(handle.compact(opts, multipart)))
            .map_err(to_py_err)?;
        let d = PyDict::new(py);
        d.set_item("files_considered", s.files_considered)?;
        d.set_item("files_skipped", s.files_skipped)?;
        d.set_item("partitions_compacted", s.partitions_compacted)?;
        d.set_item("bins", s.bins)?;
        d.set_item("files_removed", s.files_removed)?;
        d.set_item("files_added", s.files_added)?;
        d.set_item("bytes_removed", s.bytes_removed)?;
        d.set_item("bytes_added", s.bytes_added)?;
        d.set_item("rows_rewritten", s.rows_rewritten)?;
        d.set_item("batches_read", s.batches_read)?;
        d.set_item("parallel_bins", s.parallel_bins)?;
        d.set_item("commits", s.commits)?;
        d.set_item("commit_retries", s.commit_retries)?;
        d.set_item("bins_dropped", s.bins_dropped)?;
        d.set_item("replan_rounds", s.replan_rounds)?;
        d.set_item("largest_bin_files", s.largest_bin_files)?;
        d.set_item("plan_ms", s.plan_ms)?;
        d.set_item("rewrite_ms", s.rewrite_ms)?;
        d.set_item("commit_ms", s.commit_ms)?;
        d.set_item("version", s.version)?;
        d.set_item("dry_run", s.dry_run)?;
        d.set_item("pk_index_segments_written", s.pk_index_segments_written)?;
        d.set_item("pk_index_entries_written", s.pk_index_entries_written)?;
        d.set_item("pk_index_write_failures", s.pk_index_write_failures)?;
        // The keys delta-rs's optimize returns, so a caller can log either result alike.
        d.set_item("numFilesAdded", s.files_added)?;
        d.set_item("numFilesRemoved", s.files_removed)?;
        d.set_item("partitionsOptimized", s.partitions_compacted)?;
        d.set_item("numBatches", s.batches_read)?;
        d.set_item("totalConsideredFiles", s.files_considered)?;
        d.set_item("totalFilesSkipped", s.files_skipped)?;
        Ok(d.into_any().unbind())
    }

    /// Delete the primary-key index segments that no live file names and that are older
    /// than `min_age_hours`. The age protects a writer between its segment write and its
    /// commit. `dry_run=True` reports what it would delete.
    #[pyo3(signature = (min_age_hours = 24.0, dry_run = false))]
    fn pk_index_gc(
        &mut self,
        py: Python<'_>,
        min_age_hours: f64,
        dry_run: bool,
    ) -> PyResult<Py<PyAny>> {
        let min_age = std::time::Duration::try_from_secs_f64(min_age_hours * 3600.0)
            .map_err(|e| PyValueError::new_err(format!("invalid min_age_hours: {e}")))?;
        let handle = &mut self.handle;
        let s = py
            .detach(|| runtime().block_on(handle.pk_index_gc(min_age, dry_run)))
            .map_err(to_py_err)?;
        let d = PyDict::new(py);
        d.set_item("listed", s.listed)?;
        d.set_item("referenced", s.referenced)?;
        d.set_item("deleted", s.deleted)?;
        d.set_item("kept_young", s.kept_young)?;
        d.set_item("kept_unknown", s.kept_unknown)?;
        d.set_item("bytes_deleted", s.bytes_deleted)?;
        d.set_item("errors", s.errors)?;
        d.set_item("dry_run", dry_run)?;
        Ok(d.into_any().unbind())
    }

    /// Returns the keys delta-rs's `DeltaTable.restore` returns, plus the committed `version`.
    #[pyo3(signature = (version, *, commit_metadata = None))]
    fn restore(
        &mut self,
        py: Python<'_>,
        version: u64,
        commit_metadata: Option<HashMap<String, String>>,
    ) -> PyResult<Py<PyAny>> {
        let metadata = commit_metadata.map(|m| {
            m.into_iter()
                .map(|(k, v)| (k, Value::String(v)))
                .collect::<HashMap<String, Value>>()
        });
        let handle = &mut self.handle;
        let metrics = py
            .detach(|| runtime().block_on(handle.restore(version, metadata)))
            .map_err(to_py_err)?;
        let d = PyDict::new(py);
        d.set_item("numRemovedFile", metrics.num_removed_file)?;
        d.set_item("numRestoredFile", metrics.num_restored_file)?;
        d.set_item("version", self.handle.version())?;
        Ok(d.into_any().unbind())
    }

    /// Commit metadata of the most recent `limit` commits, oldest first.
    fn history(&self, py: Python<'_>, limit: usize) -> PyResult<Py<PyAny>> {
        let table = self.handle.table().clone();
        let infos = py
            .detach(|| {
                runtime().block_on(async move {
                    let h: Vec<_> = table.history(Some(limit)).await?.collect();
                    Ok::<_, Error>(h)
                })
            })
            .map_err(to_py_err)?;

        let out = PyList::empty(py);
        for info in infos {
            let d = PyDict::new(py);
            d.set_item("operation", info.operation.clone())?;
            let flat = PyDict::new(py);
            for (k, v) in &info.info {
                flat.set_item(k, v.to_string())?;
            }
            d.set_item("info", flat)?;
            out.append(d)?;
        }
        Ok(out.into())
    }
}

/// Set the byte cap of the process-wide probe cache, evicting entries down to it. `0`
/// turns the cache off. The default comes from `DELTALITE_PROBE_CACHE_BYTES` (128 MiB
/// when unset).
#[pyfunction]
fn set_probe_cache_max_bytes(max_bytes: usize) {
    ProbeCache::global().set_max_bytes(max_bytes);
}

/// Drop every entry of the process-wide probe cache.
#[pyfunction]
fn clear_probe_cache() {
    ProbeCache::global().clear();
}

/// Size and counters of the process-wide probe cache.
#[pyfunction]
fn probe_cache_stats(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let s = ProbeCache::global().stats();
    let d = PyDict::new(py);
    d.set_item("entries", s.entries)?;
    d.set_item("bytes", s.bytes)?;
    d.set_item("max_bytes", s.max_bytes)?;
    d.set_item("hits", s.hits)?;
    d.set_item("misses", s.misses)?;
    d.set_item("inserts", s.inserts)?;
    d.set_item("evictions", s.evictions)?;
    Ok(d.into_any().unbind())
}

/// Free and total permits of each process-wide budget that every upsert and compaction
/// of this process shares, and the acquisitions that wait for each:
/// `{"partitions": {"available": .., "total": .., "waiters": ..}, "files": {..},
/// "buffer_kb": {..}, "fetch_kb": {..}}`. The byte budgets count KiB. It takes no
/// lock and does no I/O, so a caller can read it while a call of this process hangs.
#[pyfunction]
fn limits_snapshot(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let s = ProcessLimits::global().snapshot();
    let d = PyDict::new(py);
    for budget in [
        Budget::Partitions,
        Budget::Files,
        Budget::Buffer,
        Budget::Fetch,
    ] {
        let b = s.get(budget);
        let entry = PyDict::new(py);
        entry.set_item("available", b.available)?;
        entry.set_item("total", b.total)?;
        entry.set_item("waiters", b.waiters)?;
        d.set_item(budget.name(), entry)?;
    }
    Ok(d.into_any().unbind())
}

#[pymodule]
fn deltalite(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<DeltaLiteTable>()?;
    m.add_function(wrap_pyfunction!(set_probe_cache_max_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(clear_probe_cache, m)?)?;
    m.add_function(wrap_pyfunction!(probe_cache_stats, m)?)?;
    m.add_function(wrap_pyfunction!(limits_snapshot, m)?)?;
    m.add_class::<UpsertStats>()?;
    m.add_class::<Scd2UpsertStats>()?;
    m.add_class::<Scd2CloseMissingKeysStats>()?;
    m.add("DeltaLiteError", m.py().get_type::<DeltaLiteError>())?;
    m.add(
        "DeltaLiteCommitConflictError",
        m.py().get_type::<DeltaLiteCommitConflictError>(),
    )?;
    m.add(
        "DeltaLiteSchemaMismatchError",
        m.py().get_type::<DeltaLiteSchemaMismatchError>(),
    )?;
    m.add(
        "DeltaLiteTableNotFoundError",
        m.py().get_type::<DeltaLiteTableNotFoundError>(),
    )?;
    m.add(
        "DeltaLiteUnsupportedTableError",
        m.py().get_type::<DeltaLiteUnsupportedTableError>(),
    )?;
    m.add(
        "DeltaLiteSourceTooLargeError",
        m.py().get_type::<DeltaLiteSourceTooLargeError>(),
    )?;
    m.add(
        "DeltaLiteTimeoutError",
        m.py().get_type::<DeltaLiteTimeoutError>(),
    )?;
    Ok(())
}
