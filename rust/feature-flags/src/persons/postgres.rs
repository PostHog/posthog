//! Flag evaluation's reads from and writes to the persons database: the person and its static
//! cohort memberships, group properties, and hash key overrides. The override write and the check
//! before it also read the team's experience continuity flags from the non-persons database.

use std::{
    collections::{HashMap, HashSet},
    future::Future,
    sync::Mutex,
    time::{Duration, Instant},
};

use common_cookieless::COOKIELESS_SENTINEL_VALUE;
use common_database::{PostgresReader, PostgresWriter};
use common_metrics::inc;
use common_types::{Person, PersonId, TeamId};
use rand::Rng;
use serde_json::Value;
use sqlx::{
    postgres::{PgConnection, PgRow},
    Acquire, Row,
};
use tokio::time::timeout;
use tokio_retry::{
    strategy::{jitter, ExponentialBackoff},
    RetryIf,
};
use tracing::{debug, error, instrument, warn};

#[cfg(test)]
use std::cell::RefCell;

use crate::{
    api::errors::FlagError,
    cohorts::cohort_models::CohortId,
    database::{
        get_connection_with_metrics, get_writer_connection_with_metrics, pool_names, PostgresRouter,
    },
    flags::{
        flag_group_type_mapping::GroupTypeIndex,
        flag_matching::{
            before_persons_db_deadline, FlagEvaluationState, HashKeyOverrideLookupResult,
        },
        flag_matching_utils::{
            classify_db_error, db_operations, flag_error_is_foreign_key_constraint,
            should_retry_on_error, track_db_error, track_unretried_db_error,
        },
    },
    handler::with_canonical_log,
    metrics::consts::{
        FLAG_COHORT_PROCESSING_TIME, FLAG_COHORT_QUERY_TIME, FLAG_DATABASE_ERROR_COUNTER,
        FLAG_DEFINITION_QUERY_TIME, FLAG_EVALUATION_ERROR_COUNTER,
        FLAG_EXPERIENCE_CONTINUITY_REQUESTS_COUNTER, FLAG_GROUP_PROCESSING_TIME,
        FLAG_GROUP_QUERY_TIME, FLAG_HASH_KEY_PROCESSING_TIME, FLAG_HASH_KEY_QUERY_RESULT,
        FLAG_HASH_KEY_REPLICA_CHECK, FLAG_HASH_KEY_RETRIES_COUNTER, FLAG_HASH_KEY_WRITES_COUNTER,
        FLAG_PERSON_PROCESSING_TIME, FLAG_PERSON_QUERY_TIME,
    },
    utils::token_log::{redact_secret_keys, redact_secret_keys_each},
};

/// Enough to size a rate nobody has measured, small enough that the extra primary load is noise.
const REPLICA_STALENESS_SAMPLE_RATE: f64 = 0.01;

/// Bounds how long a detached check can occupy the writer pool. Covers connection acquisition as
/// well as the query, so a saturated pool kills the task here rather than at its acquire timeout.
const REPLICA_STALENESS_CHECK_TIMEOUT: Duration = Duration::from_millis(50);

#[cfg(test)]
thread_local! {
    static FETCH_CALLS: RefCell<u64> = const { RefCell::new(0) };
    static HASH_KEY_OVERRIDE_LOOKUPS: RefCell<u64> = const { RefCell::new(0) };
}

/// Result from the person + static cohort query branch.
struct PersonCohortResult {
    person: Option<Person>,
    /// `None` when person not found (state's cohort_matches stays unset).
    /// `Some(empty map)` when person found but no static cohorts to check.
    /// `Some(results)` when person found and cohorts checked.
    cohort_matches: Option<HashMap<CohortId, bool>>,
}

/// Result from the group properties query branch.
struct GroupResult {
    group_properties: HashMap<GroupTypeIndex, HashMap<String, Value>>,
}

/// Fetch person data and static cohort membership from the persons_reader pool.
///
/// Acquires its own connection. The person query and cohort query run sequentially
/// because cohort lookup depends on the person_id returned by the person query.
async fn fetch_person_and_cohorts(
    reader: &PostgresReader,
    team_id: TeamId,
    distinct_id: &str,
    static_cohort_ids: &[CohortId],
) -> Result<PersonCohortResult, FlagError> {
    let conn_acquisition_start = Instant::now();
    let conn_result = get_connection_with_metrics(
        reader,
        pool_names::PERSONS_READER,
        "fetch_person_properties",
    )
    .await;
    let conn_acquisition_duration = conn_acquisition_start.elapsed();

    let mut conn = match conn_result {
        Ok(conn) => {
            debug!(
                conn_acquisition_ms = conn_acquisition_duration.as_millis(),
                "persons_reader connection acquired for person+cohort query"
            );
            conn
        }
        Err(e) => {
            let (pool_size, pool_idle, pool_in_use) =
                if let Some(stats) = reader.as_ref().get_pool_stats() {
                    (
                        stats.size,
                        stats.num_idle as u32,
                        stats.size.saturating_sub(stats.num_idle as u32),
                    )
                } else {
                    (0, 0, 0)
                };

            warn!(
                conn_acquisition_ms = conn_acquisition_duration.as_millis(),
                pool_size = pool_size,
                pool_idle = pool_idle,
                pool_in_use = pool_in_use,
                error = ?e,
                "Failed to acquire persons_reader connection for person+cohort query"
            );

            return Err(FlagError::from(e));
        }
    };

    let query_labels = [
        ("pool".to_string(), pool_names::PERSONS_READER.to_string()),
        ("team_id".to_string(), team_id.to_string()),
    ];

    // First query: Get person data from the distinct_id (person_id and person_properties)
    // TRICKY: sometimes we don't have a person_id ingested by the time we get a `/flags` request for a given
    // distinct_id. There's two cases for that:
    // 1. there's a race condition between person ingestion and flag evaluation.  In that case, only the first flag request
    // be missing a person id, and all subsequent requests will have a person id.  That means the first flag evaluation could be wrong, but all subsequent ones will be correct.  Not a huge problem.
    // 2. the distinct_id is associated with an anonymous or cookieless user.  In that case, it's fine to not return a person ID and to never return person properties.  This is handled by just
    // returning an empty HashMap for person properties whenever I actually need them, and then obviously any condition that depends on person properties will return false.
    // That's fine though, we shouldn't error out just because we can't find a person ID.
    let person_query_start = Instant::now();
    let person_query_timer = common_metrics::timing_guard(FLAG_PERSON_QUERY_TIME, &query_labels);
    let person = Person::from_distinct_id(&mut conn, team_id, distinct_id).await?;
    person_query_timer.fin();
    let person_query_duration = person_query_start.elapsed();
    with_canonical_log(|log| {
        log.person_queries += 1;
        log.person_query_time_ms += person_query_duration.as_millis() as u64;
    });

    if person_query_duration.as_millis() > 500 {
        warn!(
            duration_ms = person_query_duration.as_millis(),
            distinct_id = %redact_secret_keys(distinct_id),
            team_id = team_id,
            sql_summary =
                "SELECT person_id, properties with INNER JOIN from persondistinctid to person",
            "Slow person query detected"
        );
    } else {
        debug!(
            duration_ms = person_query_duration.as_millis(),
            distinct_id = %redact_secret_keys(distinct_id),
            team_id = team_id,
            "Person query completed"
        );
    }

    let cohort_matches = if let Some(ref person) = person {
        if !static_cohort_ids.is_empty() {
            let cohort_query = r#"
                    WITH cohort_membership AS (
                        SELECT c.cohort_id,
                               CASE WHEN pc.cohort_id IS NOT NULL THEN true ELSE false END AS is_member
                        FROM unnest($1::integer[]) AS c(cohort_id)
                        LEFT JOIN posthog_cohortpeople AS pc
                          ON pc.person_id = $2
                          AND pc.cohort_id = c.cohort_id
                    )
                    SELECT cohort_id, is_member
                    FROM cohort_membership
                "#;

            let cohort_query_start = Instant::now();
            let cohort_timer = common_metrics::timing_guard(FLAG_COHORT_QUERY_TIME, &query_labels);
            let cohort_rows = sqlx::query(cohort_query)
                .bind(static_cohort_ids)
                .bind(person.id)
                .fetch_all(&mut *conn)
                .await?;
            cohort_timer.fin();
            let cohort_query_duration = cohort_query_start.elapsed();
            with_canonical_log(|log| {
                log.static_cohort_queries += 1;
                log.cohort_query_time_ms += cohort_query_duration.as_millis() as u64;
            });

            if cohort_query_duration.as_millis() > 200 {
                warn!(
                    duration_ms = cohort_query_duration.as_millis(),
                    person_id = person.id,
                    cohort_count = static_cohort_ids.len(),
                    sql_summary =
                        "SELECT cohort membership with LEFT JOIN from UNNEST to cohortpeople",
                    "Slow cohort query detected"
                );
            } else {
                debug!(
                    duration_ms = cohort_query_duration.as_millis(),
                    person_id = person.id,
                    cohort_count = static_cohort_ids.len(),
                    "Cohort query completed"
                );
            }

            let cohort_processing_timer =
                common_metrics::timing_guard(FLAG_COHORT_PROCESSING_TIME, &[]);
            let cohort_results: HashMap<CohortId, bool> = cohort_rows
                .into_iter()
                .map(|row| {
                    let cohort_id: CohortId = row.get("cohort_id");
                    let is_member: bool = row.get("is_member");
                    (cohort_id, is_member)
                })
                .collect();
            cohort_processing_timer.fin();

            Some(cohort_results)
        } else {
            // TRICKY: if there are no static cohorts to check, we want to return an empty map to show that
            // we checked the cohorts and found no matches. I want to differentiate from returning None, which
            // would indicate that that we had an error doing this evaluation in the first place.
            // i.e.: if there are no static cohort ID matches, it means we checked, and if there's None, it means something
            // went wrong.  This is handled in the caller.
            Some(HashMap::new())
        }
    } else {
        None
    };

    Ok(PersonCohortResult {
        person,
        cohort_matches,
    })
}

/// Fetch group properties from the database.
///
/// Acquires its own connection from the provided reader pool.
/// Independent of person/cohort queries, so it can run concurrently.
///
/// NOTE: `posthog_group` lives in the persons database (same as person/cohort
/// tables), so this uses the same `persons_reader` pool. The two connections
/// acquired in parallel (one for person+cohort, one for groups) both come from
/// the same pool.
async fn fetch_group_properties(
    reader: &PostgresReader,
    team_id: TeamId,
    group_type_to_key: &HashMap<GroupTypeIndex, String>,
) -> Result<GroupResult, FlagError> {
    let conn_acquisition_start = Instant::now();
    let conn_result =
        get_connection_with_metrics(reader, pool_names::PERSONS_READER, "fetch_group_properties")
            .await;
    let conn_acquisition_duration = conn_acquisition_start.elapsed();

    let mut conn = match conn_result {
        Ok(conn) => {
            debug!(
                conn_acquisition_ms = conn_acquisition_duration.as_millis(),
                "persons_reader connection acquired for group query"
            );
            conn
        }
        Err(e) => {
            let (pool_size, pool_idle, pool_in_use) =
                if let Some(stats) = reader.as_ref().get_pool_stats() {
                    (
                        stats.size,
                        stats.num_idle as u32,
                        stats.size.saturating_sub(stats.num_idle as u32),
                    )
                } else {
                    (0, 0, 0)
                };

            warn!(
                conn_acquisition_ms = conn_acquisition_duration.as_millis(),
                pool_size = pool_size,
                pool_idle = pool_idle,
                pool_in_use = pool_in_use,
                error = ?e,
                "Failed to acquire persons_reader connection for group query"
            );

            return Err(FlagError::from(e));
        }
    };

    let query_labels = [
        ("pool".to_string(), pool_names::PERSONS_READER.to_string()),
        ("team_id".to_string(), team_id.to_string()),
    ];

    let group_query = r#"
        SELECT
            g.group_type_index,
            g.group_properties
        FROM posthog_group g
        INNER JOIN UNNEST($2::integer[], $3::text[]) AS t(group_type_index, group_key)
            ON g.group_type_index = t.group_type_index AND g.group_key = t.group_key
        WHERE g.team_id = $1
    "#;

    let (group_type_indexes_vec, group_keys_vec): (Vec<GroupTypeIndex>, Vec<String>) =
        group_type_to_key
            .iter()
            .map(|(&k, v)| (k, v.clone()))
            .unzip();

    let group_query_start = Instant::now();
    let group_query_timer = common_metrics::timing_guard(FLAG_GROUP_QUERY_TIME, &query_labels);
    let groups = sqlx::query(group_query)
        .bind(team_id)
        .bind(&group_type_indexes_vec)
        .bind(&group_keys_vec)
        .fetch_all(&mut *conn)
        .await?;
    group_query_timer.fin();
    let group_query_duration = group_query_start.elapsed();
    with_canonical_log(|log| {
        log.group_queries += 1;
        log.group_query_time_ms += group_query_duration.as_millis() as u64;
    });

    if group_query_duration.as_millis() > 300 {
        warn!(
            duration_ms = group_query_duration.as_millis(),
            team_id = team_id,
            group_pair_count = group_type_to_key.len(),
            sql_summary =
                "SELECT group properties with UNNEST for group_type_index, group_key pairs",
            "Slow group query detected"
        );
    } else {
        debug!(
            duration_ms = group_query_duration.as_millis(),
            team_id = team_id,
            group_pair_count = group_type_to_key.len(),
            result_count = groups.len(),
            "Group query completed"
        );
    }

    let group_processing_timer = common_metrics::timing_guard(FLAG_GROUP_PROCESSING_TIME, &[]);
    let group_properties = groups
        .into_iter()
        .filter_map(|row| {
            let group_type_index: GroupTypeIndex = row.get("group_type_index");
            let properties: Value = row.get("group_properties");

            if let Value::Object(props) = properties {
                Some((group_type_index, props.into_iter().collect()))
            } else {
                None
            }
        })
        .collect();
    group_processing_timer.fin();

    Ok(GroupResult { group_properties })
}

/// Apply person and cohort results to the flag evaluation state.
///
/// `distinct_id` is intentionally not injected here. `evaluate_all_feature_flags`
/// folds `self.distinct_id` into `person_property_overrides` upfront via
/// `merge_distinct_id_into_person_properties`, and overrides extend on top of
/// these DB-loaded properties at merge time, so adding `distinct_id` here would
/// just be overwritten on the way out.
fn apply_person_cohort_to_state(state: &mut FlagEvaluationState, result: PersonCohortResult) {
    let person_processing_timer = common_metrics::timing_guard(FLAG_PERSON_PROCESSING_TIME, &[]);

    if let Some(ref person) = result.person {
        state.set_person_id(person.id);
        state.set_person_uuid(person.uuid);
    }

    if let Some(cohort_matches) = result.cohort_matches {
        state.set_cohort_matches(cohort_matches);
    }

    let mut person_properties: HashMap<String, Value> = if let Some(ref person) = result.person {
        match person.properties.as_object() {
            Some(obj) => obj.iter().map(|(k, v)| (k.clone(), v.clone())).collect(),
            None => HashMap::new(),
        }
    } else {
        HashMap::new()
    };

    // PersonMetadata fields (top-level columns on the persons table) are written under a
    // sentinel prefix to avoid colliding with user-set properties of the same name (e.g.
    // a customer setting `properties.created_at` for their own analytics). The matcher
    // applies the prefix when `filter.prop_type == PersonMetadata` — see `match_property`.
    // The field list lives in `PERSON_METADATA_FIELDS`; each field needs a match arm below
    // mapping it to the persons-table column to read. A field added to that list without an arm
    // here falls through `_ => continue` and is silently never injected, so keep the two in sync.
    if let Some(ref person) = result.person {
        for field in crate::properties::property_matching::PERSON_METADATA_FIELDS {
            let value = match *field {
                "created_at" => Value::String(person.created_at.to_rfc3339()),
                _ => continue,
            };
            person_properties.insert(
                crate::properties::property_matching::person_metadata_key(field),
                value,
            );
        }
    }

    state.set_person_properties(person_properties);
    person_processing_timer.fin();
}

/// Fetch and locally cache all properties for a given distinct ID and team ID.
///
/// This function fetches person, cohort, and group properties and applies them to the
/// evaluation state. When groups are needed, person+cohort and group queries run in
/// parallel via `tokio::try_join!`, each acquiring its own connection from the same pool.
#[instrument(skip_all, fields(
    team_id = %team_id,
    distinct_id = %redact_secret_keys(&distinct_id),
    cohort_ids = ?static_cohort_ids,
    group_type_to_key = ?group_type_to_key
))]
pub(crate) async fn fetch_and_locally_cache_all_relevant_properties(
    flag_evaluation_state: &mut FlagEvaluationState,
    reader: PostgresReader,
    distinct_id: String,
    team_id: TeamId,
    group_type_to_key: &HashMap<GroupTypeIndex, String>,
    static_cohort_ids: Vec<CohortId>,
) -> Result<(), FlagError> {
    // Add the test-specific counter increment
    #[cfg(test)]
    increment_fetch_calls_count();

    // Track database property fetch in canonical log
    with_canonical_log(|log| log.db_property_fetches += 1);

    // Log pool stats before attempting connections
    if let Some(stats) = reader.as_ref().get_pool_stats() {
        debug!(
            pool_size = stats.size,
            pool_idle = stats.num_idle,
            pool_in_use = stats.size.saturating_sub(stats.num_idle as u32),
            "Connection pool stats before acquiring connection"
        );
    }

    if !group_type_to_key.is_empty() {
        // SAFETY: tokio::try_join! polls both futures on the same task via cooperative
        // scheduling. with_canonical_log borrows a task-local RefCell synchronously (no
        // .await while borrowed), so double-borrow cannot occur. Do NOT refactor this
        // to tokio::spawn: that would run the futures on separate tasks, which do not
        // inherit the CANONICAL_LOG task-local scope (see handler/canonical_log.rs),
        // causing with_canonical_log to silently no-op and drop canonical-log counters.
        let (person_cohort, group) = tokio::try_join!(
            fetch_person_and_cohorts(&reader, team_id, &distinct_id, &static_cohort_ids),
            fetch_group_properties(&reader, team_id, group_type_to_key),
        )
        .inspect_err(|e| track_unretried_db_error(e, db_operations::FETCH_PROPERTIES))?;

        apply_person_cohort_to_state(flag_evaluation_state, person_cohort);
        // Mark every requested index as fetched, not just the ones the query returned a
        // row for. The group query is authoritative for all requested (index, key) pairs,
        // so "no row" means the group genuinely has no properties. Recording that keeps it
        // distinguishable from "prep never ran", which is what
        // `FlagEvaluationState::group_properties_pending` keys on.
        for &idx in group_type_to_key.keys() {
            flag_evaluation_state.mark_group_properties_fetched(idx);
        }
        for (idx, props) in group.group_properties {
            flag_evaluation_state.set_group_properties(idx, props);
        }
    } else {
        let person_cohort =
            fetch_person_and_cohorts(&reader, team_id, &distinct_id, &static_cohort_ids)
                .await
                .inspect_err(|e| track_unretried_db_error(e, db_operations::FETCH_PROPERTIES))?;
        apply_person_cohort_to_state(flag_evaluation_state, person_cohort);
    }

    Ok(())
}

/// Runs the hash key override lookup. It owns copies of the matcher fields it reads, so it can
/// run while the property fetch borrows the matcher mutably.
pub(crate) struct HashKeyOverrideLookup {
    pub(crate) router: PostgresRouter,
    pub(crate) team_id: TeamId,
    pub(crate) distinct_id: String,
    pub(crate) skip_writes: bool,
    pub(crate) persons_db_deadline: Option<tokio::time::Instant>,
}

impl HashKeyOverrideLookup {
    /// See [`HashKeyOverrideLookup::process_hash_key_override`] for more details.
    pub(crate) async fn run(
        self,
        hash_key_override: Option<String>,
    ) -> HashKeyOverrideLookupResult {
        let hash_key_timer = common_metrics::timing_guard(FLAG_HASH_KEY_PROCESSING_TIME, &[]);
        let (hash_key_overrides, flag_hash_key_override_error) = {
            common_metrics::inc(FLAG_EXPERIENCE_CONTINUITY_REQUESTS_COUNTER, &[], 1);
            with_canonical_log(|log| log.outcome_marks.mark_needs_persons());
            match hash_key_override {
                Some(hash_key) => {
                    let target_distinct_ids = vec![self.distinct_id.clone(), hash_key.clone()];
                    self.process_hash_key_override(hash_key, target_distinct_ids)
                        .await
                }
                // If no hash key override is provided, we need to look up existing overrides.
                // Most of the time this is fine because our client side sdks usually include $anon_distinct_id in their requests,
                // but if a customer is using hash key overrides across a client sdk and a server sdk then the experience
                // will be inconsistent because server sdks won't include $anon_distinct_id in their requests.
                // In addition, this behavior is consistent with /decide.
                None => {
                    match before_persons_db_deadline(
                        self.persons_db_deadline,
                        db_operations::GET_HASH_KEY_OVERRIDES,
                        get_feature_flag_hash_key_overrides(
                            self.router.get_persons_reader().clone(),
                            pool_names::PERSONS_READER,
                            self.router.get_persons_writer().clone(),
                            self.team_id,
                            vec![self.distinct_id.clone()],
                        ),
                    )
                    .await
                    {
                        Ok(overrides) => (Some(overrides), false),
                        Err(e) => {
                            error!(
                                    "Failed to get feature flag hash key overrides for team {} distinct_id {}: {:?}",
                                    self.team_id, redact_secret_keys(&self.distinct_id), e
                                );
                            (None, true)
                        }
                    }
                }
            }
        };

        // If there was an error in processing hash key overrides, increment the error counter
        if flag_hash_key_override_error {
            let reason = "hash_key_override_error";
            common_metrics::inc(
                FLAG_EVALUATION_ERROR_COUNTER,
                &[("reason".to_string(), reason.to_string())],
                1,
            );
        }

        hash_key_timer
            .label(
                "outcome",
                if flag_hash_key_override_error {
                    "error"
                } else {
                    "success"
                },
            )
            .fin();

        // Track hash key override status in canonical log
        if flag_hash_key_override_error {
            with_canonical_log(|log| log.hash_key_override_status = Some("error"));
        } else if let Some(ref overrides) = hash_key_overrides {
            let status = if overrides.is_empty() {
                "empty"
            } else {
                "found"
            };
            with_canonical_log(|log| log.hash_key_override_status = Some(status));
        }

        match hash_key_overrides {
            Some(overrides) if !flag_hash_key_override_error => {
                HashKeyOverrideLookupResult::Found(overrides)
            }
            _ if flag_hash_key_override_error => HashKeyOverrideLookupResult::Failed,
            _ => HashKeyOverrideLookupResult::NotNeeded,
        }
    }

    /// Processes hash key overrides for feature flags with experience continuity enabled.
    ///
    /// This method handles the logic for managing hash key overrides, which are used to ensure
    /// consistent feature flag experiences across different distinct IDs (e.g., when a user logs in).
    /// It performs the following steps:
    ///
    /// 1. Checks if a hash key override needs to be written by comparing the current distinct ID
    ///    with the provided hash key
    /// 2. If needed, writes the hash key override to the database using the writer connection
    /// 3. Increments metrics to track successful/failed hash key override writes
    /// 4. Retrieves and returns the current hash key overrides for the target distinct IDs
    ///
    /// Returns a tuple containing:
    /// - Option<HashMap<String, String>>: The hash key overrides if successfully retrieved, None if there was an error
    /// - bool: Whether there was an error during processing (true = error occurred)
    #[instrument(skip_all, fields(team_id = %self.team_id, distinct_id = %redact_secret_keys(&self.distinct_id)))]
    async fn process_hash_key_override(
        &self,
        hash_key: String,
        target_distinct_ids: Vec<String>,
    ) -> (Option<HashMap<String, String>>, bool) {
        let should_write = match before_persons_db_deadline(
            self.persons_db_deadline,
            db_operations::SHOULD_WRITE_HASH_KEY_OVERRIDE,
            should_write_hash_key_override(
                &self.router,
                self.team_id,
                self.distinct_id.clone(),
                hash_key.clone(),
            ),
        )
        .await
        {
            Ok(should_write) => should_write,
            Err(e) => {
                error!(
                    "Failed to check if hash key override should be written for team {} distinct_id {}: {:?}",
                    self.team_id, redact_secret_keys(&self.distinct_id), e
                );
                inc(
                    FLAG_EVALUATION_ERROR_COUNTER,
                    &[("reason".to_string(), e.evaluation_error_code())],
                    1,
                );
                return (None, true);
            }
        };

        let mut writing_hash_key_override = false;

        if should_write {
            if self.skip_writes {
                tracing::debug!(
                    team_id = self.team_id,
                    distinct_id = %redact_secret_keys(&self.distinct_id),
                    "SKIP_WRITES: skipping hash key override write to PostgreSQL"
                );
            } else {
                // NB: this is the only method that writes to the database
                if let Err(e) = before_persons_db_deadline(
                    self.persons_db_deadline,
                    db_operations::SET_HASH_KEY_OVERRIDES,
                    set_feature_flag_hash_key_overrides(
                        &self.router,
                        self.team_id,
                        target_distinct_ids.clone(),
                        hash_key.clone(),
                    ),
                )
                .await
                {
                    error!("Failed to set feature flag hash key overrides for team {} distinct_id {} hash_key {}: {:?}", self.team_id, redact_secret_keys(&self.distinct_id), redact_secret_keys(&hash_key), e);
                    inc(
                        FLAG_EVALUATION_ERROR_COUNTER,
                        &[("reason".to_string(), e.evaluation_error_code())],
                        1,
                    );
                    return (None, true);
                }
                writing_hash_key_override = true;
            }
        }

        inc(
            FLAG_HASH_KEY_WRITES_COUNTER,
            &[(
                "successful_write".to_string(),
                writing_hash_key_override.to_string(),
            )],
            1,
        );

        // When we're writing a hash_key_override, we query the main database (writer), not the replica (reader)
        // This is because we need to make sure the write is successful before we read it back
        // to avoid read-after-write consistency issues with database replication lag
        let (database_for_reading, pool_name) = if writing_hash_key_override {
            (
                self.router.get_persons_writer().clone(),
                pool_names::PERSONS_WRITER,
            )
        } else {
            (
                self.router.get_persons_reader().clone(),
                pool_names::PERSONS_READER,
            )
        };

        match before_persons_db_deadline(
            self.persons_db_deadline,
            db_operations::GET_HASH_KEY_OVERRIDES,
            get_feature_flag_hash_key_overrides(
                database_for_reading,
                pool_name,
                self.router.get_persons_writer().clone(),
                self.team_id,
                target_distinct_ids,
            ),
        )
        .await
        {
            Ok(overrides) => (Some(overrides), false),
            Err(e) => {
                error!("Failed to get feature flag hash key overrides for team {} distinct_id {}: {:?}", self.team_id, redact_secret_keys(&self.distinct_id), e);
                inc(
                    FLAG_EVALUATION_ERROR_COUNTER,
                    &[("reason".to_string(), e.evaluation_error_code())],
                    1,
                );
                (None, true)
            }
        }
    }
}

/// Records `flags_hash_key_retries_total` and the `retried` label on `flags_database_error_total`
/// for one hash key override call.
///
/// `RetryIf` evaluates its condition before it checks whether any delays remain. The error alone
/// therefore does not tell an attempt whether a retry follows it. The caller can also drop the
/// call during the backoff, for example when the request times out. A failed attempt therefore
/// counts as retried only when the next attempt starts. If the call ends before that, `Drop`
/// records the error as not retried.
struct HashKeyRetryMetrics {
    team_id: TeamId,
    operation: &'static str,
    retries: usize,
    attempts: Mutex<Attempts>,
}

#[derive(Default)]
struct Attempts {
    started: usize,
    error_awaiting_retry: Option<(&'static str, Option<String>)>,
}

impl HashKeyRetryMetrics {
    fn new(team_id: TeamId, operation: &'static str, retries: usize) -> Self {
        Self {
            team_id,
            operation,
            retries,
            attempts: Mutex::default(),
        }
    }

    fn start(&self) {
        let mut attempts = self.attempts.lock().unwrap();
        if attempts.started > 0 {
            common_metrics::inc(
                FLAG_HASH_KEY_RETRIES_COUNTER,
                &[
                    ("team_id".to_string(), self.team_id.to_string()),
                    ("operation".to_string(), self.operation.to_string()),
                ],
                1,
            );
            if let Some((error_type, timeout_subtype)) = attempts.error_awaiting_retry.take() {
                track_db_error(error_type, timeout_subtype.as_deref(), self.operation, true);
            }
        }
        attempts.started += 1;
    }

    /// Records the error of the attempt that started last and returns whether `RetryIf` retries it.
    fn fail(&self, error: &FlagError) -> bool {
        let mut attempts = self.attempts.lock().unwrap();
        let will_retry = attempts.started <= self.retries && should_retry_on_error(error);
        if let Some((error_type, timeout_subtype)) = classify_db_error(error) {
            if will_retry {
                attempts.error_awaiting_retry =
                    Some((error_type, timeout_subtype.map(str::to_owned)));
            } else {
                track_db_error(error_type, timeout_subtype, self.operation, false);
            }
        }
        will_retry
    }
}

impl Drop for HashKeyRetryMetrics {
    fn drop(&mut self) {
        let error = self
            .attempts
            .get_mut()
            .ok()
            .and_then(|attempts| attempts.error_awaiting_retry.take());
        if let Some((error_type, timeout_subtype)) = error {
            track_db_error(
                error_type,
                timeout_subtype.as_deref(),
                self.operation,
                false,
            );
        }
    }
}

/// Runs a hash key override call and retries it after each of `retry_delays` while
/// `should_retry_on_error` accepts the error. `log_retry` runs for each error that gets a retry.
///
/// `HashKeyRetryMetrics::fail` is the `RetryIf` condition, so the metrics and the retry come from
/// one decision.
async fn retry_hash_key_call<T, Fut>(
    team_id: TeamId,
    operation: &'static str,
    retry_delays: Vec<Duration>,
    mut attempt: impl FnMut() -> Fut,
    log_retry: impl Fn(&FlagError),
) -> Result<T, FlagError>
where
    Fut: Future<Output = Result<T, FlagError>>,
{
    let metrics = HashKeyRetryMetrics::new(team_id, operation, retry_delays.len());
    RetryIf::spawn(
        retry_delays,
        || {
            metrics.start();
            attempt()
        },
        |e: &FlagError| {
            let will_retry = metrics.fail(e);
            if will_retry {
                log_retry(e);
            }
            will_retry
        },
    )
    .await
}

/// Retrieves feature flag hash key overrides for a list of distinct IDs with retry logic.
///
/// This function fetches any hash key overrides that have been set for feature flags
/// for the given distinct IDs. It handles priority by giving precedence to the first
/// distinct ID in the list. The operation is retried once (2 total attempts) with
/// exponential backoff on transient database errors.
///
/// `pool_name` labels the connection metrics. Callers pass either the persons reader or the
/// persons writer, and both arrive here as the same type, so only the caller knows which.
pub(crate) async fn get_feature_flag_hash_key_overrides(
    reader: PostgresReader,
    pool_name: &'static str,
    persons_writer: PostgresWriter,
    team_id: TeamId,
    distinct_id_and_hash_key_override: Vec<String>,
) -> Result<HashMap<String, String>, FlagError> {
    // Track hash key override lookups for testing
    #[cfg(test)]
    increment_hash_key_override_lookup_count();

    let retry_delays: Vec<Duration> = ExponentialBackoff::from_millis(50)
        .max_delay(Duration::from_millis(300))
        .take(1) // 1 retry = 2 total attempts
        .map(jitter)
        .collect();

    retry_hash_key_call(
        team_id,
        db_operations::GET_HASH_KEY_OVERRIDES,
        retry_delays,
        || {
            try_get_feature_flag_hash_key_overrides(
                &reader,
                pool_name,
                &persons_writer,
                team_id,
                &distinct_id_and_hash_key_override,
            )
        },
        |e| {
            tracing::warn!(
                team_id = %team_id,
                distinct_ids = ?redact_secret_keys_each(&distinct_id_and_hash_key_override),
                error = ?e,
                "Hash key override query failed, will retry"
            );
        },
    )
    .await
}

/// Internal function that performs the actual hash key override retrieval.
/// This is separated to make it easy to retry with tokio-retry.
async fn try_get_feature_flag_hash_key_overrides(
    reader: &PostgresReader,
    pool_name: &'static str,
    persons_writer: &PostgresWriter,
    team_id: TeamId,
    distinct_id_and_hash_key_override: &[String],
) -> Result<HashMap<String, String>, FlagError> {
    let mut feature_flag_hash_key_overrides = HashMap::new();
    let mut conn =
        get_connection_with_metrics(reader, pool_name, "get_feature_flag_hash_key_overrides")
            .await?;

    let query_start = Instant::now();
    let rows = fetch_override_rows(&mut conn, team_id, distinct_id_and_hash_key_override).await?;
    let query_duration = query_start.elapsed();

    // Nothing below needs the reader connection, and this function is on the hottest path.
    drop(conn);

    // The join keeps a person row even when it has no override, so no rows at all means this pool
    // could not see any of the requested distinct IDs. That is a different miss from seeing at
    // least one and finding no override.
    let any_distinct_id_found = !rows.is_empty();

    if query_duration.as_millis() > 200 {
        warn!(
            duration_ms = query_duration.as_millis(),
            team_id = team_id,
            distinct_id_count = distinct_id_and_hash_key_override.len(),
            sql_summary = "SELECT person_id, hash_key overrides with LEFT JOIN",
            "Slow hash override lookup query detected"
        );
    } else {
        debug!(
            duration_ms = query_duration.as_millis(),
            team_id = team_id,
            distinct_id_count = distinct_id_and_hash_key_override.len(),
            "Hash override lookup query completed"
        );
    }

    // Process results to build person mapping and collect any existing overrides
    let mut person_id_to_distinct_id = HashMap::new();
    let mut overrides = Vec::new();

    for row in rows {
        let person_id: PersonId = row.get("person_id");
        let distinct_id: String = row.get("distinct_id");

        person_id_to_distinct_id.insert(person_id, distinct_id);

        // Collect overrides where they exist
        if let Some((feature_flag_key, hash_key)) = row_override(&row) {
            overrides.push((feature_flag_key, hash_key, person_id));
        }
    }

    // Sort and process overrides, with the distinct_id at the start of the array having priority
    // We want the highest priority to go last in sort order, so it's the latest update in the hashmap
    let mut sorted_overrides = overrides;
    if !distinct_id_and_hash_key_override.is_empty() {
        sorted_overrides.sort_by_key(|(_, _, person_id)| {
            if person_id_to_distinct_id.get(person_id)
                == Some(&distinct_id_and_hash_key_override[0])
            {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Less
            }
        });
    }

    for (feature_flag_key, hash_key, _) in sorted_overrides {
        feature_flag_hash_key_overrides.insert(feature_flag_key, hash_key);
    }

    // Track whether query returned overrides to understand cache optimization potential
    let result_label = if feature_flag_hash_key_overrides.is_empty() {
        "empty"
    } else {
        "has_overrides"
    };
    common_metrics::inc(
        FLAG_HASH_KEY_QUERY_RESULT,
        &[("result".to_string(), result_label.to_string())],
        1,
    );

    if pool_name == pool_names::PERSONS_READER
        && feature_flag_hash_key_overrides.is_empty()
        && rand::thread_rng().gen_bool(REPLICA_STALENESS_SAMPLE_RATE)
    {
        // Detached, so a sampled request never waits on the primary. The cost is that the check
        // runs slightly after the served read, so an override that replicates in that gap counts
        // as a disagreement. That inflates the rate rather than hiding lag.
        let persons_writer = persons_writer.clone();
        let distinct_ids = distinct_id_and_hash_key_override.to_vec();
        tokio::spawn(async move {
            check_primary_for_stale_empty(
                &persons_writer,
                team_id,
                &distinct_ids,
                any_distinct_id_found,
            )
            .await;
        });
    }

    Ok(feature_flag_hash_key_overrides)
}

/// Tells apart the two causes of an empty result: the person has no override, or the row has not
/// replicated. Only the second is wrong, and the served metrics cannot separate them.
///
/// The answer is counted and thrown away. Serving it would make this a partial fix, and the rate
/// would then measure the fix.
///
/// Diagnostic. Remove once the rate is known.
async fn check_primary_for_stale_empty(
    persons_writer: &PostgresWriter,
    team_id: TeamId,
    distinct_id_and_hash_key_override: &[String],
    any_distinct_id_found_on_replica: bool,
) {
    let check = primary_has_override(persons_writer, team_id, distinct_id_and_hash_key_override);

    // Both booleans test "any requested distinct ID", not one specific person, so with several
    // distinct IDs (the $anon_distinct_id case) the split between the two disagree buckets is
    // approximate: the replica may have seen one distinct ID while missing the person that owns the
    // primary override. The aggregate disagreement rate is unaffected.
    let outcome = match timeout(REPLICA_STALENESS_CHECK_TIMEOUT, check).await {
        Err(_) => "timeout",
        Ok(Err(_)) => "error",
        Ok(Ok(false)) => "agree",
        Ok(Ok(true)) if any_distinct_id_found_on_replica => "disagree_override_missing",
        Ok(Ok(true)) => "disagree_person_missing",
    };

    common_metrics::inc(
        FLAG_HASH_KEY_REPLICA_CHECK,
        &[("outcome".to_string(), outcome.to_string())],
        1,
    );
}

/// The served read and the staleness check must agree on what counts as an override, or the
/// disagree metrics measure the gap between two tests rather than replica lag.
fn row_override(row: &PgRow) -> Option<(String, String)> {
    let feature_flag_key: String = row.try_get("feature_flag_key").ok()?;
    let hash_key: String = row.try_get("hash_key").ok()?;
    Some((feature_flag_key, hash_key))
}

/// Both the served read and the staleness check run this, so a disagreement between them means
/// the data differed, not the question.
async fn fetch_override_rows(
    conn: &mut PgConnection,
    team_id: TeamId,
    distinct_id_and_hash_key_override: &[String],
) -> Result<Vec<PgRow>, FlagError> {
    // Get person data and their hash key overrides in one query.
    // Every cookieless visitor shares the sentinel, so a stored sentinel would give all of them
    // the same variant. The join skips those rows and still keeps the person row.
    let hash_override_query = r#"
            SELECT
                ppd.person_id,
                ppd.distinct_id,
                fhko.feature_flag_key,
                fhko.hash_key
            FROM posthog_persondistinctid ppd
            LEFT JOIN posthog_featureflaghashkeyoverride fhko
                ON fhko.person_id = ppd.person_id
                AND fhko.team_id = ppd.team_id
                AND fhko.hash_key <> $3
            WHERE ppd.team_id = $1
                AND ppd.distinct_id = ANY($2)
                AND ppd.is_deleted = false
        "#;

    sqlx::query(hash_override_query)
        .bind(team_id)
        .bind(distinct_id_and_hash_key_override)
        .bind(COOKIELESS_SENTINEL_VALUE)
        .fetch_all(&mut *conn)
        .await
        .map_err(FlagError::from)
}

/// The write check and the write both run this query, so they agree on which overrides exist.
/// A stored cookieless sentinel does not count as an override, so the bulk insert replaces it
/// with a real key.
const PERSONS_WITH_EXISTING_OVERRIDES_QUERY: &str = r#"
    SELECT DISTINCT
        p.person_id,
        existing.feature_flag_key
    FROM posthog_persondistinctid p
    LEFT JOIN posthog_featureflaghashkeyoverride existing
        ON existing.person_id = p.person_id AND existing.team_id = p.team_id
        AND existing.hash_key <> $3
    WHERE p.team_id = $1
        AND p.distinct_id = ANY($2)
        AND p.is_deleted = false
        AND EXISTS (SELECT 1 FROM posthog_person WHERE id = p.person_id AND team_id = p.team_id AND is_deleted = false)
"#;

/// Asks the primary whether any override exists for these distinct IDs.
async fn primary_has_override(
    persons_writer: &PostgresWriter,
    team_id: TeamId,
    distinct_id_and_hash_key_override: &[String],
) -> Result<bool, FlagError> {
    let mut conn = get_connection_with_metrics(
        persons_writer,
        pool_names::PERSONS_WRITER,
        // Its own operation name, so these stay out of the served read's metrics.
        "get_feature_flag_hash_key_overrides_replica_check",
    )
    .await?;

    let rows = fetch_override_rows(&mut conn, team_id, distinct_id_and_hash_key_override).await?;

    Ok(rows.iter().any(|row| row_override(row).is_some()))
}

/// Sets feature flag hash key overrides for a list of distinct IDs.
///
/// This function creates hash key overrides for all active feature flags that have
/// experience continuity enabled. It includes retry logic for handling race conditions
/// with person deletions.
pub(crate) async fn set_feature_flag_hash_key_overrides(
    router: &PostgresRouter,
    team_id: TeamId,
    distinct_ids: Vec<String>,
    hash_key_override: String,
) -> Result<bool, FlagError> {
    let retry_delays: Vec<Duration> = ExponentialBackoff::from_millis(100)
        .max_delay(Duration::from_millis(300))
        .take(2)
        .map(jitter) // Add jitter to prevent thundering herd
        .collect();

    retry_hash_key_call(
        team_id,
        db_operations::SET_HASH_KEY_OVERRIDES,
        retry_delays,
        || {
            try_set_feature_flag_hash_key_overrides(
                router,
                team_id,
                &distinct_ids,
                &hash_key_override,
            )
        },
        |e| {
            if flag_error_is_foreign_key_constraint(e) {
                tracing::info!(
                    team_id = %team_id,
                    distinct_ids = ?redact_secret_keys_each(&distinct_ids),
                    error = ?e,
                    "Hash key override setting failed due to a person deletion race condition, will retry"
                );
            }
        },
    )
    .await
}

/// Internal function that performs the actual hash key override setting.
/// This is separated to make it easy to retry with tokio-retry.
async fn try_set_feature_flag_hash_key_overrides(
    router: &PostgresRouter,
    team_id: TeamId,
    distinct_ids: &[String],
    hash_key_override: &str,
) -> Result<bool, FlagError> {
    // Get connection from persons writer for the transaction
    let mut persons_conn = get_writer_connection_with_metrics(
        router.get_persons_writer(),
        pool_names::PERSONS_WRITER,
        "set_feature_flag_hash_key_overrides",
    )
    .await?;
    let mut transaction = persons_conn.begin().await?;
    // The foreign key from posthog_featureflaghashkeyoverride to posthog_person is deferred.
    // Postgres checks deferred keys at COMMIT. statement_timeout does not cover COMMIT. When
    // another transaction holds FOR UPDATE on the person row, as a delete does, the commit waits
    // until that transaction ends or the request times out. This statement moves the check into
    // the INSERT, where statement_timeout applies.
    sqlx::query("SET CONSTRAINTS ALL IMMEDIATE")
        .execute(&mut *transaction)
        .await?;

    // Query 1: Get all person data - person_ids + existing overrides + validation (person pool)

    // Query 2: Get all active feature flags with experience continuity (non-person pool)
    let flags_query = r#"
            SELECT flag.key
            FROM posthog_featureflag flag
            JOIN posthog_team team ON flag.team_id = team.id
            WHERE team.id = $1
                AND flag.ensure_experience_continuity = TRUE
                AND flag.active = TRUE
                AND flag.deleted = FALSE
        "#;

    // Query 3: Bulk insert hash key overrides (person pool)
    // A stored sentinel is not a real continuity key, so this replaces it. Any other stored
    // key is one the person bucketed on, so it stays.
    let bulk_insert_query = r#"
            INSERT INTO posthog_featureflaghashkeyoverride (team_id, person_id, feature_flag_key, hash_key)
            SELECT $1, person_id, flag_key, $2
            FROM UNNEST($3::bigint[], $4::text[]) AS t(person_id, flag_key)
            ON CONFLICT (team_id, person_id, feature_flag_key) DO UPDATE
                SET hash_key = EXCLUDED.hash_key
                WHERE posthog_featureflaghashkeyoverride.hash_key = $5
        "#;

    let result: Result<u64, FlagError> = async {
        // Step 1: Get all person data (person_ids + existing overrides + validation)
        let person_query_labels = [
            (
                "query".to_string(),
                "person_data_with_overrides".to_string(),
            ),
            (
                "operation".to_string(),
                db_operations::SET_HASH_KEY_OVERRIDES.to_string(),
            ),
            ("pool".to_string(), pool_names::PERSONS_WRITER.to_string()),
            ("team_id".to_string(), team_id.to_string()),
        ];
        let person_query_start = Instant::now();
        let person_query_timer =
            common_metrics::timing_guard(FLAG_PERSON_QUERY_TIME, &person_query_labels);
        let person_data_rows = sqlx::query(PERSONS_WITH_EXISTING_OVERRIDES_QUERY)
            .bind(team_id)
            .bind(distinct_ids)
            .bind(COOKIELESS_SENTINEL_VALUE)
            .fetch_all(&mut *transaction)
            .await
            .map_err(FlagError::from)?;
        person_query_timer.fin();
        let person_query_duration = person_query_start.elapsed();

        if person_query_duration.as_millis() > 200 {
            warn!(
                duration_ms = person_query_duration.as_millis(),
                team_id = team_id,
                distinct_id_count = distinct_ids.len(),
                sql_summary = "SELECT person_id with LEFT JOIN to existing hash_key overrides",
                "Slow person data query detected in set_hash_key_overrides"
            );
        } else {
            debug!(
                duration_ms = person_query_duration.as_millis(),
                team_id = team_id,
                distinct_id_count = distinct_ids.len(),
                "Person data query completed in set_hash_key_overrides"
            );
        }

        if person_data_rows.is_empty() {
            return Ok(0); // No persons found, nothing to insert
        }

        // Process person data - collect person_ids and existing overrides
        let mut person_ids = HashSet::new();
        let mut existing_overrides = HashSet::new();

        for row in person_data_rows {
            let person_id: i64 = row.get("person_id");
            person_ids.insert(person_id);

            // Handle existing overrides (can be NULL from LEFT JOIN)
            if let Ok(flag_key) = row.try_get::<String, _>("feature_flag_key") {
                existing_overrides.insert((person_id, flag_key));
            }
        }

        let person_ids_vec: Vec<i64> = person_ids.into_iter().collect();

        // Step 2: Get active feature flags (from non-person pool)
        // Get separate connection for non-persons query
        let mut non_persons_conn = get_connection_with_metrics(
            router.get_non_persons_reader(),
            pool_names::NON_PERSONS_READER,
            db_operations::SET_HASH_KEY_OVERRIDES,
        )
        .await
        .map_err(FlagError::from)?;

        let flags_labels = [
            (
                "query".to_string(),
                "active_flags_with_continuity".to_string(),
            ),
            (
                "operation".to_string(),
                db_operations::SET_HASH_KEY_OVERRIDES.to_string(),
            ),
            (
                "pool".to_string(),
                pool_names::NON_PERSONS_READER.to_string(),
            ),
            ("team_id".to_string(), team_id.to_string()),
        ];
        let flags_query_start = Instant::now();
        let flags_query_timer =
            common_metrics::timing_guard(FLAG_DEFINITION_QUERY_TIME, &flags_labels);
        let flag_rows = sqlx::query(flags_query)
            .bind(team_id)
            .fetch_all(&mut *non_persons_conn)
            .await
            .map_err(FlagError::from)?;
        flags_query_timer.fin();
        let flags_query_duration = flags_query_start.elapsed();

        if flags_query_duration.as_millis() > 200 {
            warn!(
                duration_ms = flags_query_duration.as_millis(),
                team_id = team_id,
                sql_summary =
                    "SELECT active feature flags with ensure_experience_continuity = true",
                "Slow active flags query detected in set_hash_key_overrides"
            );
        } else {
            debug!(
                duration_ms = flags_query_duration.as_millis(),
                team_id = team_id,
                "Active flags query completed in set_hash_key_overrides"
            );
        }

        let flag_keys: Vec<String> = flag_rows
            .iter()
            .map(|row| row.get::<String, _>("key"))
            .collect();

        if flag_keys.is_empty() {
            return Ok(0); // No flags to override
        }

        // Step 3: Build values for bulk insert
        // Create all person-flag combinations that need to be inserted
        let values_to_insert: Vec<(i64, String)> = person_ids_vec
            .iter()
            .flat_map(|pid| flag_keys.iter().map(move |fk| (*pid, fk.clone())))
            .filter(|(pid, fk)| {
                // Skip if override already exists
                !existing_overrides.contains(&(*pid, fk.clone()))
            })
            .collect();

        if values_to_insert.is_empty() {
            return Ok(0); // Nothing to insert
        }

        // Separate the tuples into parallel arrays for UNNEST
        let (person_ids_to_insert, flag_keys_to_insert): (Vec<i64>, Vec<String>) =
            values_to_insert.into_iter().unzip();

        // Step 4: Bulk insert (person pool)
        let insert_labels = [
            ("query".to_string(), "bulk_insert_overrides".to_string()),
            (
                "operation".to_string(),
                db_operations::SET_HASH_KEY_OVERRIDES.to_string(),
            ),
            ("pool".to_string(), pool_names::PERSONS_WRITER.to_string()),
            ("team_id".to_string(), team_id.to_string()),
        ];
        let insert_start = Instant::now();
        let insert_timer = common_metrics::timing_guard(FLAG_PERSON_QUERY_TIME, &insert_labels);
        let result = sqlx::query(bulk_insert_query)
            .bind(team_id)
            .bind(hash_key_override)
            .bind(&person_ids_to_insert)
            .bind(&flag_keys_to_insert)
            .bind(COOKIELESS_SENTINEL_VALUE)
            .execute(&mut *transaction)
            .await
            .map_err(FlagError::from)?;
        insert_timer.fin();
        let insert_duration = insert_start.elapsed();

        if insert_duration.as_millis() > 200 {
            warn!(
                duration_ms = insert_duration.as_millis(),
                team_id = team_id,
                row_count = person_ids_to_insert.len(),
                sql_summary = "INSERT INTO hash_key_override with UNNEST bulk insert",
                "Slow bulk insert query detected in set_hash_key_overrides"
            );
        } else {
            debug!(
                duration_ms = insert_duration.as_millis(),
                team_id = team_id,
                row_count = person_ids_to_insert.len(),
                "Bulk insert query completed in set_hash_key_overrides"
            );
        }

        Ok(result.rows_affected())
    }
    .await;

    match result {
        Ok(rows_affected) => {
            // Commit the transaction if successful
            transaction.commit().await.map_err(|e| {
                FlagError::DatabaseError(e, Some("Failed to commit transaction".to_string()))
            })?;
            Ok(rows_affected > 0)
        }
        Err(e) => {
            // Rollback the transaction on error
            transaction.rollback().await.map_err(|e| {
                FlagError::DatabaseError(e, Some("Failed to rollback transaction".to_string()))
            })?;
            Err(e)
        }
    }
}

/// Checks if hash key overrides should be written for a given distinct ID.
///
/// This function determines if there are any active feature flags with experience
/// continuity enabled that don't already have hash key overrides for the given
/// distinct ID.
async fn should_write_hash_key_override(
    router: &PostgresRouter,
    team_id: TeamId,
    distinct_id: String,
    hash_key_override: String,
) -> Result<bool, FlagError> {
    let retry_delays: Vec<Duration> = ExponentialBackoff::from_millis(100)
        .max_delay(Duration::from_millis(300))
        .take(2)
        .map(jitter) // Add jitter to prevent thundering herd
        .collect();
    let distinct_ids = vec![distinct_id, hash_key_override];

    retry_hash_key_call(
        team_id,
        db_operations::SHOULD_WRITE_HASH_KEY_OVERRIDE,
        retry_delays,
        || try_should_write_hash_key_override(router, team_id, &distinct_ids),
        |_| {},
    )
    .await
}

/// Internal function that performs the actual hash key override check.
/// This is separated to make it easy to retry with tokio-retry.
async fn try_should_write_hash_key_override(
    router: &PostgresRouter,
    team_id: TeamId,
    distinct_ids: &[String],
) -> Result<bool, FlagError> {
    // Query 1: Get person_ids and existing overrides from person pool in one shot

    // Query 2: Get feature flags from non-person pool
    let flags_query = r#"
        SELECT key FROM posthog_featureflag flag
        JOIN posthog_team team ON flag.team_id = team.id
        WHERE team.id = $1
            AND flag.ensure_experience_continuity = TRUE
            AND flag.active = TRUE
            AND flag.deleted = FALSE
    "#;

    // Log pool states before attempting connections
    let persons_reader_stats = router.get_persons_reader().get_pool_stats();
    let non_persons_reader_stats = router.get_non_persons_reader().get_pool_stats();

    if let (Some(pr_stats), Some(npr_stats)) = (&persons_reader_stats, &non_persons_reader_stats) {
        let pr_utilization =
            (pr_stats.size - pr_stats.num_idle as u32) as f64 / pr_stats.size as f64;
        let npr_utilization =
            (npr_stats.size - npr_stats.num_idle as u32) as f64 / npr_stats.size as f64;

        if pr_utilization > 0.8 || npr_utilization > 0.8 {
            warn!(
                team_id = %team_id,
                distinct_ids = ?redact_secret_keys_each(distinct_ids),
                persons_reader_pool_size = pr_stats.size,
                persons_reader_idle = pr_stats.num_idle,
                persons_reader_utilization_pct = pr_utilization * 100.0,
                non_persons_reader_pool_size = npr_stats.size,
                non_persons_reader_idle = npr_stats.num_idle,
                non_persons_reader_utilization_pct = npr_utilization * 100.0,
                "High pool utilization before should_write_hash_key_override"
            );
        }
    }

    // Step 1: Get person data and existing overrides (scoped connection)
    let person_data_rows = {
        let persons_conn_start = Instant::now();
        let mut persons_conn = get_connection_with_metrics(
            router.get_persons_reader(),
            pool_names::PERSONS_READER,
            "should_write_check",
        )
        .await
        .map_err(FlagError::from)?;
        let persons_conn_acquisition_time = persons_conn_start.elapsed();

        if persons_conn_acquisition_time > Duration::from_millis(100) {
            warn!(
                team_id = %team_id,
                pool = pool_names::PERSONS_READER,
                acquisition_ms = persons_conn_acquisition_time.as_millis(),
                "Slow connection acquisition from persons_reader pool"
            );
        }

        let person_query_labels = [
            (
                "query".to_string(),
                "person_data_with_overrides".to_string(),
            ),
            ("operation".to_string(), "should_write_check".to_string()),
            ("pool".to_string(), pool_names::PERSONS_READER.to_string()),
            ("team_id".to_string(), team_id.to_string()),
        ];
        let person_query_timer =
            common_metrics::timing_guard(FLAG_PERSON_QUERY_TIME, &person_query_labels);
        let person_data_rows = sqlx::query(PERSONS_WITH_EXISTING_OVERRIDES_QUERY)
            .bind(team_id)
            .bind(distinct_ids)
            .bind(COOKIELESS_SENTINEL_VALUE)
            .fetch_all(&mut *persons_conn)
            .await
            .map_err(|e| {
                // Track timeout errors with detailed context
                if common_database::is_timeout_error(&e) {
                    let timeout_type =
                        common_database::extract_timeout_type(&e).unwrap_or("unknown_timeout");

                    common_metrics::inc(
                        FLAG_DATABASE_ERROR_COUNTER,
                        &[
                            ("error_type".to_string(), "timeout".to_string()),
                            ("timeout_type".to_string(), timeout_type.to_string()),
                            ("pool".to_string(), pool_names::PERSONS_READER.to_string()),
                            (
                                "operation".to_string(),
                                db_operations::SHOULD_WRITE_HASH_KEY_OVERRIDE.to_string(),
                            ),
                        ],
                        1,
                    );

                    warn!(
                        team_id = %team_id,
                        pool = pool_names::PERSONS_READER,
                        timeout_type = timeout_type,
                        error = ?e,
                        "Query timed out on persons_reader pool"
                    );
                }
                FlagError::DatabaseError(e, Some("Failed to fetch person data".to_string()))
            })?;
        person_query_timer.fin();

        person_data_rows
    };

    // If no person_ids found, there's nothing to check
    if person_data_rows.is_empty() {
        return Ok(false);
    }

    // Step 2: Process data without holding any connections
    let existing_flag_keys: HashSet<String> = person_data_rows
        .iter()
        .filter_map(|row| row.try_get::<String, _>("feature_flag_key").ok())
        .collect();

    // Step 3: Get active feature flags with experience continuity (scoped connection)
    let flag_rows = {
        let non_persons_conn_start = Instant::now();
        let mut non_persons_conn = get_connection_with_metrics(
            router.get_non_persons_reader(),
            pool_names::NON_PERSONS_READER,
            "should_write_check",
        )
        .await
        .map_err(FlagError::from)?;
        let non_persons_conn_acquisition_time = non_persons_conn_start.elapsed();

        if non_persons_conn_acquisition_time > Duration::from_millis(100) {
            warn!(
                team_id = %team_id,
                pool = pool_names::NON_PERSONS_READER,
                acquisition_ms = non_persons_conn_acquisition_time.as_millis(),
                "Slow connection acquisition from non_persons_reader pool"
            );
        }

        let flags_labels = [
            (
                "query".to_string(),
                "active_flags_with_continuity".to_string(),
            ),
            ("operation".to_string(), "should_write_check".to_string()),
            (
                "pool".to_string(),
                pool_names::NON_PERSONS_READER.to_string(),
            ),
            ("team_id".to_string(), team_id.to_string()),
        ];
        let flags_query_timer =
            common_metrics::timing_guard(FLAG_DEFINITION_QUERY_TIME, &flags_labels);
        let rows = sqlx::query(flags_query)
            .bind(team_id)
            .fetch_all(&mut *non_persons_conn)
            .await
            .map_err(|e| {
                // Track timeout errors with detailed context
                if common_database::is_timeout_error(&e) {
                    let timeout_type =
                        common_database::extract_timeout_type(&e).unwrap_or("unknown_timeout");

                    common_metrics::inc(
                        FLAG_DATABASE_ERROR_COUNTER,
                        &[
                            ("error_type".to_string(), "timeout".to_string()),
                            ("timeout_type".to_string(), timeout_type.to_string()),
                            (
                                "pool".to_string(),
                                pool_names::NON_PERSONS_READER.to_string(),
                            ),
                            (
                                "operation".to_string(),
                                db_operations::SHOULD_WRITE_HASH_KEY_OVERRIDE.to_string(),
                            ),
                        ],
                        1,
                    );

                    warn!(
                        team_id = %team_id,
                        pool = pool_names::NON_PERSONS_READER,
                        timeout_type = timeout_type,
                        error = ?e,
                        "Query timed out on non_persons_reader pool"
                    );
                }
                FlagError::DatabaseError(e, Some("Failed to fetch flags".to_string()))
            })?;
        flags_query_timer.fin();

        rows
        // Connection automatically released here when non_persons_conn goes out of scope
    };

    // Step 4: Check if there are any flags that don't have overrides
    for row in flag_rows {
        let flag_key: String = row.get("key");
        if !existing_flag_keys.contains(&flag_key) {
            return Ok(true); // Found a flag without override
        }
    }

    Ok::<bool, FlagError>(false) // All flags have overrides
}

#[cfg(test)]
pub(crate) fn get_fetch_calls_count() -> u64 {
    FETCH_CALLS.with(|counter| *counter.borrow())
}

#[cfg(test)]
pub(crate) fn reset_fetch_calls_count() {
    FETCH_CALLS.with(|counter| *counter.borrow_mut() = 0);
}

#[cfg(test)]
fn increment_fetch_calls_count() {
    FETCH_CALLS.with(|counter| *counter.borrow_mut() += 1);
}

#[cfg(test)]
pub(crate) fn get_hash_key_override_lookup_count() -> u64 {
    HASH_KEY_OVERRIDE_LOOKUPS.with(|counter| *counter.borrow())
}

#[cfg(test)]
pub(crate) fn reset_hash_key_override_lookup_count() {
    HASH_KEY_OVERRIDE_LOOKUPS.with(|counter| *counter.borrow_mut() = 0);
}

#[cfg(test)]
fn increment_hash_key_override_lookup_count() {
    HASH_KEY_OVERRIDE_LOOKUPS.with(|counter| *counter.borrow_mut() += 1);
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::Ordering;

    use common_database::{get_pool_with_config, PoolConfig};
    use futures::FutureExt;
    use metrics_util::debugging::DebuggingRecorder;
    use rstest::rstest;
    use serde_json::json;

    use crate::{
        config::DEFAULT_TEST_CONFIG,
        flags::flag_models::{FeatureFlag, FeatureFlagRow, FlagFilters},
        mock,
        utils::test_utils::{counter_total, CountingFailingClient, TestContext},
    };

    use super::*;

    #[tokio::test]
    async fn test_set_feature_flag_hash_key_overrides_success() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "user2".to_string();

        // Insert person
        context
            .insert_person(team.id, distinct_id.clone(), None)
            .await
            .unwrap();

        // Create a feature flag with ensure_experience_continuity = true
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                groups: vec![],
                ..Default::default()
            },
            ensure_experience_continuity: Some(true)
        );

        // Convert flag to FeatureFlagRow
        let flag_row = mock!(FeatureFlagRow, from: flag);

        // Insert the feature flag into the database
        context.insert_flag(team.id, Some(flag_row)).await.unwrap();

        // Set hash key override
        let router = context.create_postgres_router();
        set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec![distinct_id.clone()],
            "hash_key_2".to_string(),
        )
        .await
        .unwrap();

        // Retrieve hash key overrides
        let overrides = context
            .get_feature_flag_hash_key_overrides(team.id, vec![distinct_id.clone()])
            .await
            .unwrap();

        assert_eq!(
            overrides.get("test_flag"),
            Some(&"hash_key_2".to_string()),
            "Hash key override should match the set value"
        );
    }

    #[tokio::test]
    async fn test_set_feature_flag_hash_key_overrides_with_multiple_persons() {
        let context = TestContext::new(None).await;
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create 3 persons
        let person1_id = context
            .insert_person(
                team.id,
                "batch_user1".to_string(),
                Some(json!({"email": "user1@example.com"})),
            )
            .await
            .expect("Failed to insert person1");

        let _person2_id = context
            .insert_person(
                team.id,
                "batch_user2".to_string(),
                Some(json!({"email": "user2@example.com"})),
            )
            .await
            .expect("Failed to insert person2");

        let _person3_id = context
            .insert_person(
                team.id,
                "batch_user3".to_string(),
                Some(json!({"email": "user3@example.com"})),
            )
            .await
            .expect("Failed to insert person3");

        // Add additional distinct_id for person1 to test multiple distinct_ids per person
        let mut conn = context
            .get_persons_connection()
            .await
            .expect("Failed to get connection");
        let mut transaction = conn.begin().await.expect("Failed to begin transaction");

        sqlx::query(
            "INSERT INTO posthog_persondistinctid (team_id, person_id, distinct_id, version)
             VALUES ($1, $2, $3, 0)",
        )
        .bind(team.id)
        .bind(person1_id)
        .bind("batch_user1_alt")
        .execute(&mut *transaction)
        .await
        .expect("Failed to add alt distinct_id");

        transaction
            .commit()
            .await
            .expect("Failed to commit transaction");

        // Create 4 feature flags with experience continuity
        for i in 1..=4 {
            let flag_row = FeatureFlagRow {
                id: 10000 + i,
                team_id: team.id,
                name: Some(format!("Batch Test Flag {i}")),
                key: format!("batch_flag_{i}"),
                filters: json!({"groups": [{"rollout_percentage": 50}]}),
                deleted: false,
                active: true,
                ensure_experience_continuity: Some(true),
                version: Some(1),
                evaluation_runtime: None,
                evaluation_tags: None,
                bucketing_identifier: None,
                has_experiment: false,
            };
            context
                .insert_flag(team.id, Some(flag_row))
                .await
                .unwrap_or_else(|_| panic!("Failed to insert flag {i}"));
        }

        // Test batch insert with 4 distinct_ids (3 persons, 1 with alt)
        let distinct_ids = vec![
            "batch_user1".to_string(),
            "batch_user1_alt".to_string(),
            "batch_user2".to_string(),
            "batch_user3".to_string(),
        ];
        let hash_key = "batch_hash_key".to_string();

        let router = context.create_postgres_router();
        let result = set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            distinct_ids.clone(),
            hash_key.clone(),
        )
        .await
        .expect("Failed to set hash key overrides");

        assert!(result, "Should have written overrides");

        // Verify all combinations were created correctly
        // Should create overrides for all distinct_ids
        for distinct_id in &distinct_ids {
            let overrides = context
                .get_feature_flag_hash_key_overrides(team.id, vec![distinct_id.clone()])
                .await
                .unwrap_or_else(|_| panic!("Failed to get overrides for {distinct_id}"));

            assert_eq!(
                overrides.len(),
                4,
                "Should have 4 overrides for distinct_id {distinct_id}"
            );

            for i in 1..=4 {
                let flag_key = format!("batch_flag_{i}");
                assert_eq!(
                    overrides.get(&flag_key),
                    Some(&hash_key),
                    "Override for {flag_key} should be set for distinct_id {distinct_id}"
                );
            }
        }

        // Verify the actual count in the database
        // batch_user1 and batch_user1_alt map to same person, so 3 persons * 4 flags = 12 overrides
        let mut conn = context
            .get_persons_connection()
            .await
            .expect("Failed to get connection");
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM posthog_featureflaghashkeyoverride
             WHERE team_id = $1 AND hash_key = $2",
        )
        .bind(team.id)
        .bind(&hash_key)
        .fetch_one(&mut *conn)
        .await
        .expect("Failed to count overrides");

        assert_eq!(
            count, 12,
            "Should have exactly 12 overrides in database (3 persons * 4 flags)"
        );
    }

    #[tokio::test]
    async fn test_set_feature_flag_hash_key_overrides_with_with_existing_overrides() {
        let context = TestContext::new(None).await;
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create 2 persons
        let person1_id = context
            .insert_person(
                team.id,
                "existing_user1".to_string(),
                Some(json!({"email": "existing1@example.com"})),
            )
            .await
            .expect("Failed to insert person1");

        let _person2_id = context
            .insert_person(
                team.id,
                "existing_user2".to_string(),
                Some(json!({"email": "existing2@example.com"})),
            )
            .await
            .expect("Failed to insert person2");

        // Create 3 flags
        for i in 1..=3 {
            let flag_row = FeatureFlagRow {
                id: 20000 + i,
                team_id: team.id,
                name: Some(format!("Existing Test Flag {i}")),
                key: format!("existing_flag_{i}"),
                filters: json!({"groups": [{"rollout_percentage": 50}]}),
                deleted: false,
                active: true,
                ensure_experience_continuity: Some(true),
                version: Some(1),
                evaluation_runtime: None,
                evaluation_tags: None,
                bucketing_identifier: None,
                has_experiment: false,
            };
            context
                .insert_flag(team.id, Some(flag_row))
                .await
                .unwrap_or_else(|_| panic!("Failed to insert flag {i}"));
        }

        // Manually insert some existing overrides
        let mut conn = context
            .get_persons_connection()
            .await
            .expect("Failed to get connection");
        let mut transaction = conn.begin().await.expect("Failed to begin transaction");

        // Person1 has override for flag 1
        sqlx::query(
            "INSERT INTO posthog_featureflaghashkeyoverride (team_id, person_id, feature_flag_key, hash_key)
             VALUES ($1, $2, $3, $4)",
        )
        .bind(team.id)
        .bind(person1_id)
        .bind("existing_flag_1")
        .bind("old_hash")
        .execute(&mut *transaction)
        .await
        .expect("Failed to insert existing override");

        transaction
            .commit()
            .await
            .expect("Failed to commit transaction");

        // Try batch insert - should only insert the missing combinations
        let distinct_ids = vec!["existing_user1".to_string(), "existing_user2".to_string()];
        let new_hash = "new_batch_hash".to_string();

        let router = context.create_postgres_router();
        let result = set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            distinct_ids.clone(),
            new_hash.clone(),
        )
        .await
        .expect("Failed to set hash key overrides");

        assert!(result, "Should have written new overrides");

        // Verify existing overrides are preserved
        let overrides1 = context
            .get_feature_flag_hash_key_overrides(team.id, vec!["existing_user1".to_string()])
            .await
            .expect("Failed to get overrides");

        assert_eq!(
            overrides1.get("existing_flag_1"),
            Some(&"old_hash".to_string()),
            "Existing override should be preserved"
        );
        assert_eq!(
            overrides1.get("existing_flag_2"),
            Some(&new_hash),
            "New override should be added for flag 2"
        );
        assert_eq!(
            overrides1.get("existing_flag_3"),
            Some(&new_hash),
            "New override should be added for flag 3"
        );

        // Verify the count - should have 6 total (2 existing + 4 new)
        let mut conn = context
            .get_persons_connection()
            .await
            .expect("Failed to get connection");
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM posthog_featureflaghashkeyoverride WHERE team_id = $1",
        )
        .bind(team.id)
        .fetch_one(&mut *conn)
        .await
        .expect("Failed to count overrides");

        assert_eq!(
            count, 6,
            "Should have 6 total overrides (2 existing + 4 new)"
        );
    }

    #[tokio::test]
    async fn test_set_overrides_filters_inactive_and_deleted_flags() {
        let context = TestContext::new(None).await;
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create a person
        context
            .insert_person(
                team.id,
                "filter_test_user".to_string(),
                Some(json!({"email": "filter@example.com"})),
            )
            .await
            .expect("Failed to insert person");

        // Create various flags with different states
        let active_flag = FeatureFlagRow {
            id: 50001,
            team_id: team.id,
            name: Some("Active Flag".to_string()),
            key: "active_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(true),
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };

        let inactive_flag = FeatureFlagRow {
            id: 50002,
            team_id: team.id,
            name: Some("Inactive Flag".to_string()),
            key: "inactive_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: false,
            active: false, // NOT active
            ensure_experience_continuity: Some(true),
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };

        let deleted_flag = FeatureFlagRow {
            id: 50003,
            team_id: team.id,
            name: Some("Deleted Flag".to_string()),
            key: "deleted_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: true, // Deleted
            active: true,
            ensure_experience_continuity: Some(true),
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };

        let no_continuity_flag = FeatureFlagRow {
            id: 50004,
            team_id: team.id,
            name: Some("No Continuity Flag".to_string()),
            key: "no_continuity_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(false), // No experience continuity
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };

        context
            .insert_flag(team.id, Some(active_flag))
            .await
            .expect("Failed to insert active flag");
        context
            .insert_flag(team.id, Some(inactive_flag))
            .await
            .expect("Failed to insert inactive flag");
        context
            .insert_flag(team.id, Some(deleted_flag))
            .await
            .expect("Failed to insert deleted flag");
        context
            .insert_flag(team.id, Some(no_continuity_flag))
            .await
            .expect("Failed to insert no continuity flag");

        // Set overrides
        let router = context.create_postgres_router();
        let result = set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec!["filter_test_user".to_string()],
            "filter_hash".to_string(),
        )
        .await
        .expect("Should not error");

        assert!(result, "Should have written override for active flag");

        // Verify only the active flag with experience continuity got an override
        let overrides = context
            .get_feature_flag_hash_key_overrides(team.id, vec!["filter_test_user".to_string()])
            .await
            .expect("Failed to get overrides");

        assert_eq!(overrides.len(), 1, "Should have exactly 1 override");
        assert_eq!(
            overrides.get("active_flag"),
            Some(&"filter_hash".to_string())
        );
        assert_eq!(
            overrides.get("inactive_flag"),
            None,
            "Inactive flag should not have override"
        );
        assert_eq!(
            overrides.get("deleted_flag"),
            None,
            "Deleted flag should not have override"
        );
        assert_eq!(
            overrides.get("no_continuity_flag"),
            None,
            "No continuity flag should not have override"
        );
    }

    #[tokio::test]
    async fn test_should_write_hash_key_override() {
        let context = TestContext::new(None).await;
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create a person
        context
            .insert_person(
                team.id,
                "should_write_user".to_string(),
                Some(json!({"email": "should_write@example.com"})),
            )
            .await
            .expect("Failed to insert person");

        // Create a flag with experience continuity
        let flag_row = FeatureFlagRow {
            id: 60000,
            team_id: team.id,
            name: Some("Should Write Flag".to_string()),
            key: "should_write_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(true),
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };
        context
            .insert_flag(team.id, Some(flag_row))
            .await
            .expect("Failed to insert flag");

        // Test 1: Should return true when no overrides exist
        let router = context.create_postgres_router();
        let should_write = should_write_hash_key_override(
            &router,
            team.id,
            "should_write_user".to_string(),
            "hash_key_1".to_string(),
        )
        .await
        .expect("Should not error");

        assert!(should_write, "Should write when no overrides exist");

        // Now set an override
        let router = context.create_postgres_router();
        set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec!["should_write_user".to_string()],
            "hash_key_1".to_string(),
        )
        .await
        .expect("Failed to set override");

        // Test 2: Should return false when override exists
        let router = context.create_postgres_router();
        let should_write = should_write_hash_key_override(
            &router,
            team.id,
            "should_write_user".to_string(),
            "hash_key_1".to_string(),
        )
        .await
        .expect("Should not error");

        assert!(
            !should_write,
            "Should not write when override already exists"
        );

        // Test 3: Should return false for non-existent person
        let router = context.create_postgres_router();
        let should_write = should_write_hash_key_override(
            &router,
            team.id,
            "non_existent_user".to_string(),
            "hash_key_2".to_string(),
        )
        .await
        .expect("Should not error");

        assert!(!should_write, "Should not write for non-existent person");
    }

    #[tokio::test]
    async fn test_set_overrides_with_no_persons() {
        let context = TestContext::new(None).await;
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create a flag but NO persons
        let flag_row = FeatureFlagRow {
            id: 70000,
            team_id: team.id,
            name: Some("No Person Flag".to_string()),
            key: "no_person_flag".to_string(),
            filters: json!({"groups": [{"rollout_percentage": 50}]}),
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(true),
            version: Some(1),
            evaluation_runtime: None,
            evaluation_tags: None,
            bucketing_identifier: None,
            has_experiment: false,
        };
        context
            .insert_flag(team.id, Some(flag_row))
            .await
            .expect("Failed to insert flag");

        // Try to set overrides for non-existent distinct_ids
        let router = context.create_postgres_router();
        let result = set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec![
                "nonexistent_user1".to_string(),
                "nonexistent_user2".to_string(),
            ],
            "some_hash".to_string(),
        )
        .await
        .expect("Should not error even with non-existent users");

        assert!(!result, "Should return false when no persons found");

        // Verify no overrides were created
        let mut conn = context
            .get_persons_connection()
            .await
            .expect("Failed to get connection");
        let count: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM posthog_featureflaghashkeyoverride WHERE team_id = $1",
        )
        .bind(team.id)
        .fetch_one(&mut *conn)
        .await
        .expect("Failed to count overrides");

        assert_eq!(
            count, 0,
            "Should have no overrides when persons don't exist"
        );
    }

    #[rstest]
    #[case(false, None, false)]
    #[case(true, None, false)]
    #[case(true, Some("replica_check_hash_key"), true)]
    #[case(true, Some(COOKIELESS_SENTINEL_VALUE), false)]
    #[tokio::test]
    async fn test_primary_has_override_reports_only_a_real_override(
        #[case] person_exists: bool,
        #[case] stored_hash_key: Option<&str>,
        #[case] expected: bool,
    ) {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "replica_check_user".to_string();

        if person_exists {
            context
                .insert_person(team.id, distinct_id.clone(), None)
                .await
                .unwrap();
        }

        if let Some(stored_hash_key) = stored_hash_key {
            let flag = mock!(FeatureFlag,
                team_id: team.id,
                filters: FlagFilters {
                    groups: vec![],
                    ..Default::default()
                },
                ensure_experience_continuity: Some(true)
            );
            let flag_row = mock!(FeatureFlagRow, from: flag);
            context.insert_flag(team.id, Some(flag_row)).await.unwrap();

            let router = context.create_postgres_router();
            set_feature_flag_hash_key_overrides(
                &router,
                team.id,
                vec![distinct_id.clone()],
                stored_hash_key.to_string(),
            )
            .await
            .unwrap();
        }

        let found = primary_has_override(&context.persons_writer, team.id, &[distinct_id])
            .await
            .unwrap();

        // A wrong query here reports no override every time: the check reads healthy and the
        // rate it exists to measure is silently zero.
        assert_eq!(found, expected);
    }

    #[rstest]
    #[case::timeout(|| sqlx::Error::PoolTimedOut, 1, 1, 1)]
    #[case::transient(|| sqlx::Error::PoolClosed, 2, 3, 3)]
    #[tokio::test(start_paused = true)]
    async fn test_hash_key_override_retries(
        #[case] error: fn() -> sqlx::Error,
        #[case] read_attempts: usize,
        #[case] write_attempts: usize,
        #[case] check_attempts: usize,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let client = std::sync::Arc::new(CountingFailingClient::new(error));
        let router = PostgresRouter::new(
            client.clone(),
            client.clone(),
            client.clone(),
            client.clone(),
        );
        let calls = || client.calls.swap(0, Ordering::SeqCst);

        let read = get_feature_flag_hash_key_overrides(
            client.clone(),
            pool_names::PERSONS_READER,
            client.clone(),
            1,
            vec!["user".to_string()],
        )
        .await;
        assert!(read.is_err());
        assert_eq!(calls(), read_attempts, "read attempts");

        let write = set_feature_flag_hash_key_overrides(
            &router,
            1,
            vec!["user".to_string()],
            "hash".to_string(),
        )
        .await;
        assert!(write.is_err());
        assert_eq!(calls(), write_attempts, "write attempts");

        let check =
            should_write_hash_key_override(&router, 1, "user".to_string(), "hash".to_string())
                .await;
        assert!(check.is_err());
        assert_eq!(calls(), check_attempts, "check attempts");

        let counter =
            |name: &str, labels: &[(&str, &str)]| counter_total(&snapshotter, name, labels);
        for (operation, attempts) in [
            ("get_hash_key_overrides", read_attempts),
            ("set_hash_key_overrides", write_attempts),
            ("should_write_hash_key_override", check_attempts),
        ] {
            let retries = (attempts - 1) as u64;
            assert_eq!(
                counter(FLAG_HASH_KEY_RETRIES_COUNTER, &[("operation", operation)]),
                retries,
                "{operation} retries"
            );
            assert_eq!(
                counter(
                    FLAG_DATABASE_ERROR_COUNTER,
                    &[("operation", operation), ("retried", "true")]
                ),
                retries,
                "{operation} errors labeled retried"
            );
            assert_eq!(
                counter(
                    FLAG_DATABASE_ERROR_COUNTER,
                    &[("operation", operation), ("retried", "false")]
                ),
                1,
                "{operation} final error labeled not retried"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn test_hash_key_override_dropped_during_backoff_counts_no_retry() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let client = std::sync::Arc::new(CountingFailingClient::new(|| sqlx::Error::PoolClosed));

        let read = get_feature_flag_hash_key_overrides(
            client.clone(),
            pool_names::PERSONS_READER,
            client.clone(),
            1,
            vec!["user".to_string()],
        )
        .now_or_never();

        assert!(read.is_none(), "read finished instead of waiting to retry");
        assert_eq!(client.calls.load(Ordering::SeqCst), 1);
        let counter =
            |name: &str, labels: &[(&str, &str)]| counter_total(&snapshotter, name, labels);
        assert_eq!(counter(FLAG_HASH_KEY_RETRIES_COUNTER, &[]), 0);
        assert_eq!(
            counter(FLAG_DATABASE_ERROR_COUNTER, &[("retried", "true")]),
            0
        );
        assert_eq!(
            counter(FLAG_DATABASE_ERROR_COUNTER, &[("retried", "false")]),
            1
        );
    }

    #[tokio::test]
    async fn test_set_overrides_retries_transient_non_persons_acquire_failure() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        context
            .insert_person(team.id, "user".to_string(), None)
            .await
            .unwrap();

        let non_persons_reader =
            std::sync::Arc::new(CountingFailingClient::new(|| sqlx::Error::PoolClosed));
        let router = PostgresRouter::new(
            context.persons_reader.clone(),
            context.persons_writer.clone(),
            non_persons_reader.clone(),
            context.non_persons_writer.clone(),
        );

        let result = set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec!["user".to_string()],
            "hash".to_string(),
        )
        .await;

        assert!(result.is_err());
        assert_eq!(non_persons_reader.calls.load(Ordering::SeqCst), 3);
    }

    #[tokio::test]
    async fn test_set_overrides_statement_timeout_covers_person_row_lock() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let person_id = context
            .insert_person(team.id, "user".to_string(), None)
            .await
            .unwrap();
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            ensure_experience_continuity: Some(true)
        );
        context
            .insert_flag(team.id, Some(mock!(FeatureFlagRow, from: flag)))
            .await
            .unwrap();

        let persons_writer: PostgresWriter = std::sync::Arc::new(
            get_pool_with_config(
                &DEFAULT_TEST_CONFIG.get_persons_write_database_url(),
                PoolConfig {
                    statement_timeout_ms: Some(200),
                    ..PoolConfig::default()
                },
            )
            .unwrap(),
        );
        let router = PostgresRouter::new(
            context.persons_reader.clone(),
            persons_writer,
            context.non_persons_reader.clone(),
            context.non_persons_writer.clone(),
        );

        // FOR UPDATE conflicts with the KEY SHARE lock that the foreign key check takes on the
        // person row.
        let mut lock_conn = context.persons_writer.get_connection().await.unwrap();
        let mut lock_tx = lock_conn.begin().await.unwrap();
        sqlx::query("SELECT id FROM posthog_person WHERE id = $1 FOR UPDATE")
            .bind(person_id)
            .execute(&mut *lock_tx)
            .await
            .unwrap();

        let result = timeout(
            Duration::from_secs(10),
            set_feature_flag_hash_key_overrides(
                &router,
                team.id,
                vec!["user".to_string()],
                "hash".to_string(),
            ),
        )
        .await
        .expect("the write waited for the person row lock instead of timing out");
        lock_tx.rollback().await.unwrap();

        assert!(
            matches!(result, Err(FlagError::TimeoutError(_))),
            "expected a statement timeout, got {result:?}"
        );
    }

    #[test]
    fn test_apply_person_cohort_to_state_injects_person_metadata_sentinel_key() {
        use crate::properties::property_matching::person_metadata_key;
        use chrono::{TimeZone, Utc};
        use uuid::Uuid;

        let created_at = Utc.with_ymd_and_hms(2024, 1, 15, 9, 30, 0).unwrap();
        // Capture the expected RFC3339 value before `person` is moved into the result.
        let expected = created_at.to_rfc3339();

        let person = Person {
            id: 1,
            created_at,
            team_id: 1,
            uuid: Uuid::new_v4(),
            properties: json!({}),
            is_identified: true,
            is_user_id: None,
            version: Some(0),
        };

        let mut state = FlagEvaluationState::default();
        let result = PersonCohortResult {
            person: Some(person),
            cohort_matches: None,
        };

        apply_person_cohort_to_state(&mut state, result);

        // The injection arm writes Person.created_at under the sentinel prefix so that
        // person_metadata filters resolve against it (see match_property). If this arm
        // regresses, the filter silently matches nobody.
        let props = state
            .get_person_properties()
            .expect("person properties should be set");
        assert_eq!(
            props.get(&person_metadata_key("created_at")),
            Some(&Value::String(expected))
        );
    }
}
