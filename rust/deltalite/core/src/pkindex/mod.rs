//! Persisted primary-key index.
//!
//! An upsert or a compaction writes one immutable segment object per attempt under
//! `<table root>/_deltalite_pk_index/v1/`. A segment holds, per partition and per data
//! file, the sorted 64-bit hashes of the file's matchable primary keys, so a later upsert
//! can decide "this file has none of my keys" without reading the file. Data files that
//! the index covers carry their segment id in their UUIDv8 file name ([`naming`]), so a
//! reader finds the segment from the path alone. [`format`] is the byte layout and
//! [`read`] fetches the blocks of the partitions an upsert touches. In an upsert,
//! `write` collects entries and writes the segment, and `resolve` decides candidate files
//! from the segments before the partition workers run. A compaction writes one segment
//! per bin, and [`gc`] deletes the segments no live file names.
//!
//! The index is an optimisation only: a missing, stale or corrupt entry makes the reader
//! probe the file as it would without the index.

use std::fmt;
use std::str::FromStr;

pub mod format;
pub mod gc;
pub(crate) mod metrics;
pub mod naming;
pub mod read;
pub(crate) mod resolve;
pub(crate) mod write;

/// Directory under the table root that holds everything the index writes. The leading
/// `_` makes Delta readers and delta-rs vacuum treat it as hidden.
pub const INDEX_DIR: &str = "_deltalite_pk_index";

/// Directory of the v1 segment objects.
pub const FORMAT_DIR: &str = "_deltalite_pk_index/v1";

/// How a call uses the index. There is no environment toggle; callers pass the mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub enum PkIndexMode {
    /// No index reads or writes; file names stay UUIDv4.
    #[default]
    Off,
    /// Write segments and UUIDv8 file names; never read them.
    Write,
    /// Write and read, but still probe every file and count disagreements.
    Shadow,
    /// Write and read, and trust the index decisions.
    On,
}

impl PkIndexMode {
    pub const ALL: [PkIndexMode; 4] = [
        PkIndexMode::Off,
        PkIndexMode::Write,
        PkIndexMode::Shadow,
        PkIndexMode::On,
    ];

    /// Static label for options, metrics and logs.
    pub fn as_str(self) -> &'static str {
        match self {
            PkIndexMode::Off => "off",
            PkIndexMode::Write => "write",
            PkIndexMode::Shadow => "shadow",
            PkIndexMode::On => "on",
        }
    }

    /// Whether the call writes segments and UUIDv8 file names.
    pub fn writes(self) -> bool {
        !matches!(self, PkIndexMode::Off)
    }

    /// Whether the call reads segments to decide files.
    pub fn reads(self) -> bool {
        matches!(self, PkIndexMode::Shadow | PkIndexMode::On)
    }
}

impl fmt::Display for PkIndexMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for PkIndexMode {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        PkIndexMode::ALL
            .into_iter()
            .find(|m| m.as_str().eq_ignore_ascii_case(s.trim()))
            .ok_or_else(|| {
                format!("invalid pk_index mode {s:?}: expected one of off, write, shadow, on")
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mode_parses_case_insensitively_and_round_trips() {
        let cases = [
            ("off", PkIndexMode::Off),
            ("OFF", PkIndexMode::Off),
            ("write", PkIndexMode::Write),
            ("Write", PkIndexMode::Write),
            ("shadow", PkIndexMode::Shadow),
            ("sHaDoW", PkIndexMode::Shadow),
            ("on", PkIndexMode::On),
            (" ON ", PkIndexMode::On),
        ];
        for (input, want) in cases {
            assert_eq!(input.parse::<PkIndexMode>().unwrap(), want, "{input}");
        }
        for mode in PkIndexMode::ALL {
            assert_eq!(mode.as_str().parse::<PkIndexMode>().unwrap(), mode);
            assert_eq!(mode.to_string(), mode.as_str());
        }
    }

    #[test]
    fn invalid_mode_lists_the_valid_values() {
        for input in ["", "true", "1", "enabled", "o n", "shadows"] {
            let err = input.parse::<PkIndexMode>().unwrap_err();
            assert!(err.contains("off, write, shadow, on"), "{input}: {err}");
        }
    }

    #[test]
    fn mode_flags() {
        assert_eq!(PkIndexMode::default(), PkIndexMode::Off);
        let table = [
            (PkIndexMode::Off, false, false),
            (PkIndexMode::Write, true, false),
            (PkIndexMode::Shadow, true, true),
            (PkIndexMode::On, true, true),
        ];
        for (mode, writes, reads) in table {
            assert_eq!(mode.writes(), writes, "{mode}");
            assert_eq!(mode.reads(), reads, "{mode}");
        }
    }
}
