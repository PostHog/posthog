//! The person CDC feeds that `personhog-publisher` produces: the
//! `clickhouse_person_distinct_id` rows and `person_merge_events`, decoded
//! as their consumers read them and folded to the end state a reader is left with.

pub mod decode;
pub mod feed;

pub use decode::{DecodeError, DistinctIdRow, MergeEvent, MERGE_EVENT_SCHEMA_VERSION};
pub use feed::{
    DistinctIdKey, FeedState, Mapping, MappingConflict, MergeConflict, MergeLoop, PersonKey,
};
