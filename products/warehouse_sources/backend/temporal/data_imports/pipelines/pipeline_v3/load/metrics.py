from prometheus_client import Counter, Gauge, Histogram

DELTA_WRITE_DURATION_SECONDS = Histogram(
    "warehouse_load_delta_write_duration_seconds",
    "Duration of Delta Lake write operations",
    labelnames=["write_type"],
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)

DELTA_ROWS_WRITTEN_TOTAL = Counter(
    "warehouse_load_delta_rows_written_total",
    "Total rows written to Delta Lake",
)

IDEMPOTENCY_HIT_TOTAL = Counter(
    "warehouse_load_idempotency_hit_total",
    "Total idempotency cache hits (batch already processed)",
)

INCOMPLETE_RUN_COMPLETIONS_REFUSED_TOTAL = Counter(
    "warehouse_load_incomplete_run_completions_refused_total",
    "Final batches that did not complete their job because an earlier batch of the run did not load",
)

APPEND_ROLLBACK_TOTAL = Counter(
    "warehouse_load_append_rollback_total",
    "Append rollback attempts by outcome",
    labelnames=["outcome"],
)

DELTA_COMPACT_DURING_REBUILD_TOTAL = Counter(
    "warehouse_load_delta_compact_during_rebuild_total",
    "Compaction checks between the batches of a rebuild run, by outcome",
    labelnames=["outcome"],
)

PARQUET_READ_DURATION_SECONDS = Histogram(
    "warehouse_load_parquet_read_duration_seconds",
    "Duration of S3 parquet file reads",
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)

# No team or schema label on any loader metric: one series per table would grow without bound on a
# long-lived pod. Per-table detail belongs on the structured log lines.
BATCH_STEP_DURATION_SECONDS = Histogram(
    "warehouse_load_batch_step_duration_seconds",
    "Duration of one step of a batch load, by step",
    labelnames=["step"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)

DELTA_REPARTITION_DURATION_SECONDS = Histogram(
    "warehouse_load_delta_repartition_duration_seconds",
    "Duration of an in-place Delta table repartition",
    buckets=(1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0),
)

DELTA_REPARTITION_TOTAL = Counter(
    "warehouse_load_delta_repartition_total",
    "Total in-place Delta repartitions by outcome",
    labelnames=["outcome"],
)

# Unlabelled by table. A rate above zero says a swap is moving files, and the rate is its speed. The
# per-table counts, the total and the ETA are in the `repartition: swap progress` log line.
DELTA_REPARTITION_SWAP_FILES_TOTAL = Counter(
    "warehouse_load_delta_repartition_swap_files_total",
    "Files the repartition swap handled, by action",
    labelnames=["action"],
)

DELTA_REPARTITION_SWAP_BYTES_TOTAL = Counter(
    "warehouse_load_delta_repartition_swap_bytes_total",
    "Bytes of the files the repartition swap copied into the live table folder",
)

DELTA_REPARTITION_SKIP_TOTAL = Counter(
    "warehouse_load_delta_repartition_skip_total",
    "Tables over the partition-size budget that the controller skipped, by reason",
    labelnames=["reason"],
)

# Deliberately unlabelled by team: this fires on every sync of every over-fragmented table fleet-wide,
# which is the whole population the coarsening rollout is aimed at, so a team label would explode
# cardinality. `reason` is a bounded set of gate names, which is what "why isn't coarsening firing"
# actually needs; per-table detail stays in the operator-facing INFO log on a nominated table.
DELTA_COARSEN_DECLINE_TOTAL = Counter(
    "warehouse_load_delta_coarsen_decline_total",
    "Over-fragmented tables the controller declined to coarsen, by gate",
    labelnames=["reason"],
)

CDC_SEQ_GUARD_ROWS_DROPPED_TOTAL = Counter(
    "warehouse_load_cdc_seq_guard_rows_dropped_total",
    "CDC rows dropped before the write as already-applied, by reason",
    labelnames=["reason"],
)

CDC_LOAD_LABELS = ["table_mode", "write_mode", "sync_frequency"]
CDC_TABLE_MODES = frozenset({"consolidated", "cdc_only", "both"})

# _ph_cdc_timestamp is the source commit time, so this spans capture, the buffer and the load.
CDC_FRESHNESS_SECONDS = Histogram(
    "warehouse_load_cdc_freshness_seconds",
    "Seconds from the source commit of a CDC batch's oldest change to the batch landing in Delta",
    labelnames=CDC_LOAD_LABELS,
    buckets=(10, 30, 60, 120, 180, 300, 450, 600, 900, 1200, 1800, 3600, 7200, 14400, 43200, 86400),
)

CDC_MERGE_DURATION_SECONDS = Histogram(
    "warehouse_load_cdc_merge_duration_seconds",
    "Duration of the Delta write of one CDC batch",
    labelnames=CDC_LOAD_LABELS,
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)

CDC_TABLE_FILE_COUNT = Histogram(
    "warehouse_load_cdc_table_file_count",
    "Files in the Delta table after a CDC batch's write, on batches that sample the file count",
    labelnames=CDC_LOAD_LABELS,
    buckets=(1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000),
)

CDC_BATCH_ROWS = Histogram(
    "warehouse_load_cdc_batch_rows",
    "Rows written by one CDC batch",
    labelnames=CDC_LOAD_LABELS,
    buckets=(1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 50000),
)

# Non-zero means a DELETE is about to erase data the target still holds. Alert on this; enrichment
# failing has no other detector.
CDC_DELETE_ENRICHMENT_VIOLATIONS_TOTAL = Counter(
    "warehouse_load_cdc_delete_enrichment_violations_total",
    "DELETE rows that would null a data column the target currently holds",
)

# deltalite real-write path (phase 2). `outcome` is one of:
#   written    - deltalite performed the incremental merge and committed
#   fallback   - deltalite was enabled but failed (or refused), so the delta-rs MERGE ran instead
#   fallback_refused - deltalite failed and the largest touched partition is above the base budget, so
#                      the batch raised for a retry instead of running the delta-rs MERGE
DELTALITE_WRITE_TOTAL = Counter(
    "warehouse_load_deltalite_write_total",
    "Incremental merges routed to deltalite's real write path, by outcome",
    labelnames=["outcome"],
)

DELTALITE_WRITE_DURATION_SECONDS = Histogram(
    "warehouse_load_deltalite_write_duration_seconds",
    "Wall-clock time of a deltalite real write (DeltaLiteTable.upsert)",
)

# deltalite primary-key index, from the UpsertStats of each committed upsert. `mode` is the
# `warehouse-deltalite-pk-index` flag variant: off | write | shadow | on.
DELTALITE_PK_INDEX_UPSERTS_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_upserts_total",
    "Committed deltalite upserts, by primary-key index mode",
    labelnames=["mode"],
)

#   decision - hit (the index found a batch key in the file) | skipped (the index proved the file
#              key-free) | unknown (the index could not decide, so the upsert read the file)
DELTALITE_PK_INDEX_FILES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_files_total",
    "Candidate files of deltalite upserts, by primary-key index decision",
    labelnames=["mode", "decision"],
)

DELTALITE_PK_INDEX_FALLBACKS_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_fallbacks_total",
    "Files without a usable primary-key index entry, by the reason deltalite reports",
    labelnames=["reason"],
)

DELTALITE_PK_INDEX_WRITE_FAILURES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_write_failures_total",
    "Committed deltalite upserts whose primary-key index segment write failed",
    labelnames=["mode"],
)

# Must stay 0: a shadow upsert found a batch key in a file that the index called key-free, so
# `on` would have written a duplicate there. Alert on any increase. The team and schema labels are
# set only on an increase, so the series stay few.
DELTALITE_PK_INDEX_SHADOW_FALSE_NEGATIVES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_shadow_false_negatives_total",
    "Files that a shadow-mode primary-key index called key-free but that held a batch key",
    labelnames=["team_id", "schema_id"],
)

# A file the index named as holding a key that the read did not find. It costs only a read.
DELTALITE_PK_INDEX_SHADOW_FALSE_POSITIVES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_shadow_false_positives_total",
    "Files that a shadow-mode primary-key index named as holding a batch key but that held none",
)

# deltalite memory governor (capacity planning). Sizes each upsert's knobs to a fixed per-upsert
# slice of pod memory ((limit * safety - reserve) / max_concurrent), so all concurrent upserts fit
# and deltalite never falls back to the MERGE for capacity. deltalite always writes.
#   mode    - off | advisory | enforce
#   outcome - admitted | capacity_exceeded (source too big for its slice; ran at mpp=1)
DELTALITE_GOVERNOR_DECISION_TOTAL = Counter(
    "warehouse_load_deltalite_governor_decision_total",
    "deltalite governor sizing decisions, by mode and outcome",
    labelnames=["mode", "outcome"],
)

DELTALITE_GOVERNOR_PREDICTED_PEAK_MB = Histogram(
    "warehouse_load_deltalite_governor_predicted_peak_mb",
    "Predicted marginal peak RSS (MB) the governor sized an upsert against",
    buckets=(128, 256, 512, 1024, 2048, 4096, 8192, 16384),
)

DELTALITE_GOVERNOR_INFLIGHT = Gauge(
    "warehouse_load_deltalite_governor_inflight",
    "deltalite upserts currently admitted and in flight on this process",
)

DELTALITE_GOVERNOR_RESERVED_MB = Gauge(
    "warehouse_load_deltalite_governor_reserved_mb",
    "Total memory (MB) currently reserved by in-flight deltalite upserts on this process",
)

# One per run in a write that records a loaded-prefix watermark and does not complete in that write.
#   outcome - promoted | kept (the guards kept the current watermark) | incomplete (an earlier
#             batch of the run is not loaded) | error
LOADED_PREFIX_PROMOTION_TOTAL = Counter(
    "warehouse_load_loaded_prefix_promotion_total",
    "Watermark promotions after a loaded prefix of an incremental run, by outcome",
    labelnames=["outcome"],
)
