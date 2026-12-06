from prometheus_client import Counter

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

# Export a zero baseline so an increase alert can detect the first false negative.
DELTALITE_PK_INDEX_SHADOW_FALSE_NEGATIVES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_shadow_false_negatives_total",
    "Files that a shadow-mode primary-key index called key-free but that held a batch key",
)

# A file the index named as holding a key that the read did not find. It costs only a read.
DELTALITE_PK_INDEX_SHADOW_FALSE_POSITIVES_TOTAL = Counter(
    "warehouse_load_deltalite_pk_index_shadow_false_positives_total",
    "Files that a shadow-mode primary-key index named as holding a batch key but that held none",
)
