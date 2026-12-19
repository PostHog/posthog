//! Metrics of the PK index. Every label value is a `&'static str`, so no call allocates.

use metrics::counter;

/// A candidate file decided (or not) at planning time: `cache_hit`, `index_hit`,
/// `index_miss` or `unknown`.
pub(crate) fn files(decision: &'static str, n: usize) {
    if n > 0 {
        counter!("deltalite_pk_index_files_total", "decision" => decision).increment(n as u64);
    }
}

/// A file probed, or written without an entry, because the index could not be used.
pub(crate) fn fallback(reason: &'static str) {
    counter!("deltalite_pk_index_fallback_total", "reason" => reason).increment(1);
}

/// One segment read: `ok` or the read error kind.
pub(crate) fn segment_read(outcome: &'static str, bytes: u64) {
    counter!("deltalite_pk_index_segment_reads_total", "outcome" => outcome).increment(1);
    counter!("deltalite_pk_index_bytes_read_total").increment(bytes);
}

/// One segment write: `ok`, `error` or `empty` (nothing to write).
pub(crate) fn segment_write(outcome: &'static str, bytes: u64) {
    counter!("deltalite_pk_index_segment_writes_total", "outcome" => outcome).increment(1);
    if outcome == "ok" {
        counter!("deltalite_pk_index_segment_bytes_written_total").increment(bytes);
    }
}

pub(crate) fn learned_entries(n: usize) {
    if n > 0 {
        counter!("deltalite_pk_index_learned_entries_total").increment(n as u64);
    }
}

/// An upsert asked for the index on a table whose PK types have no stable hash.
pub(crate) fn unsupported() {
    counter!("deltalite_pk_index_unsupported_total").increment(1);
}

/// Shadow mode: the index and the probe disagreed. `false_negative` (the index said
/// "no key", the probe found one) must stay at zero.
pub(crate) fn shadow_mismatch(kind: &'static str) {
    counter!("deltalite_pk_index_shadow_mismatch_total", "kind" => kind).increment(1);
}
