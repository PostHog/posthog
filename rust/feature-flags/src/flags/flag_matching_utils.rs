use std::collections::{HashMap, HashSet};

use once_cell::sync::Lazy;
use serde_json::Value;
use sha1::{Digest, Sha1};

use crate::{
    api::{errors::FlagError, types::FlagValue},
    flags::flag_models::FeatureFlagId,
    metrics::consts::FLAG_DATABASE_ERROR_COUNTER,
    properties::property_models::{OperatorType, PropertyFilter},
};

const LONG_SCALE: u64 = 0xfffffffffffffff;

/// Precomputed mapping from property name to its $initial_ equivalent.
/// Source: posthog/taxonomy/taxonomy.py - PERSON_PROPERTIES_ADAPTED_FROM_EVENT + CAMPAIGN_PROPERTIES
static INITIAL_PROPERTY_MAP: Lazy<HashMap<&'static str, &'static str>> = Lazy::new(|| {
    HashMap::from([
        // PERSON_PROPERTIES_ADAPTED_FROM_EVENT
        ("$app_build", "$initial_app_build"),
        ("$app_name", "$initial_app_name"),
        ("$app_namespace", "$initial_app_namespace"),
        ("$app_version", "$initial_app_version"),
        ("$browser", "$initial_browser"),
        ("$browser_version", "$initial_browser_version"),
        ("$device_type", "$initial_device_type"),
        ("$current_url", "$initial_current_url"),
        ("$pathname", "$initial_pathname"),
        ("$os", "$initial_os"),
        ("$os_version", "$initial_os_version"),
        ("$referring_domain", "$initial_referring_domain"),
        ("$referrer", "$initial_referrer"),
        ("$screen_height", "$initial_screen_height"),
        ("$screen_width", "$initial_screen_width"),
        ("$viewport_height", "$initial_viewport_height"),
        ("$viewport_width", "$initial_viewport_width"),
        ("$raw_user_agent", "$initial_raw_user_agent"),
        // CAMPAIGN_PROPERTIES
        ("utm_source", "$initial_utm_source"),
        ("utm_medium", "$initial_utm_medium"),
        ("utm_campaign", "$initial_utm_campaign"),
        ("utm_content", "$initial_utm_content"),
        ("utm_term", "$initial_utm_term"),
        ("gclid", "$initial_gclid"),
        ("gad_source", "$initial_gad_source"),
        ("gclsrc", "$initial_gclsrc"),
        ("dclid", "$initial_dclid"),
        ("gbraid", "$initial_gbraid"),
        ("wbraid", "$initial_wbraid"),
        ("fbclid", "$initial_fbclid"),
        ("msclkid", "$initial_msclkid"),
        ("twclid", "$initial_twclid"),
        ("li_fat_id", "$initial_li_fat_id"),
        ("mc_cid", "$initial_mc_cid"),
        ("igshid", "$initial_igshid"),
        ("ttclid", "$initial_ttclid"),
        ("rdt_cid", "$initial_rdt_cid"),
        ("epik", "$initial_epik"),
        ("qclid", "$initial_qclid"),
        ("sccid", "$initial_sccid"),
        ("oppref", "$initial_oppref"),
        ("bfcid", "$initial_bfcid"),
        ("irclid", "$initial_irclid"),
        ("_kx", "$initial__kx"),
    ])
});

/// Calculates a deterministic hash value between 0 and 1 for a given identifier and salt.
///
/// This function uses SHA1 to generate a hash, then converts the first 15 characters to a number
/// between 0 and 1. The hash is deterministic for the same input values.
///
/// ## Arguments
/// * `prefix` - A prefix to add to the hash key (e.g., "holdout-")
/// * `hashed_identifier` - The main identifier to hash (e.g., user ID)
/// * `salt` - Additional string to make the hash unique (can be empty)
///
/// ## Returns
/// * `f64` - A number between 0 and 1
pub fn calculate_hash(prefix: &str, hashed_identifier: &str, salt: &str) -> Result<f64, FlagError> {
    let hash_key = format!("{prefix}{hashed_identifier}{salt}");
    let hash_value = Sha1::digest(hash_key.as_bytes());
    // We use the first 8 bytes of the hash and shift right by 4 bits
    // This is equivalent to using the first 15 hex characters (7.5 bytes) of the hash
    // as was done in the previous implementation, ensuring consistent feature flag distribution
    let hash_val: u64 = u64::from_be_bytes(hash_value[..8].try_into().unwrap()) >> 4;
    Ok(hash_val as f64 / LONG_SCALE as f64)
}

/// Populates missing `$initial_` properties from their non-initial counterparts.
///
/// This mitigates ingestion lag: `$initial_` properties are set by ingestion upon
/// first seeing a property value, but there can be a delay when writing these properties.
/// Without this, feature flag conditions filtering on `$initial_` properties would not
/// match during this window, even though the current property value exists.
///
/// Property name transformations:
/// - `$browser` -> `$initial_browser`
/// - `utm_source` -> `$initial_utm_source`
pub fn populate_missing_initial_properties(properties: &mut HashMap<String, Value>) {
    let properties_to_add: Vec<(&str, Value)> = properties
        .iter()
        .filter_map(|(key, value)| {
            let initial_key = INITIAL_PROPERTY_MAP.get(key.as_str())?;
            if !properties.contains_key(*initial_key) {
                Some((*initial_key, value.clone()))
            } else {
                None
            }
        })
        .collect();

    for (key, value) in properties_to_add {
        properties.insert(key.to_string(), value);
    }
}

/// Mirrors `$os` and `$os_name` so a flag condition keyed on either property
/// matches when the person row carries only one of them.
///
/// Web SDKs (posthog-js) report the OS as `$os`; mobile SDKs report it as
/// `$os_name`. Ingestion normalizes `$os_name` -> `$os` at write time
/// (`normalizeOsAlias` in nodejs/src/common/utils/event.ts for the event's own
/// `$os`, `personInitialAndUTMProperties` in nodejs/src/common/utils/db/utils.ts
/// for the person row), but that only covers newly-written rows, and it excludes
/// `$is_server` events; historical and un-normalized person rows can
/// carry only one of the two keys. Flag matching does exact-key lookups, so
/// without this a mobile person whose row has only `$os_name` never matches an
/// `$os` filter (and vice versa). The mirror is bidirectional so either filter
/// key works regardless of which key the person row happens to carry.
///
/// Only the missing key is filled — an already-present value is never
/// overwritten, so request overrides keep precedence over their own key.
pub fn populate_os_aliases(properties: &mut HashMap<String, Value>) {
    match (properties.get("$os"), properties.get("$os_name")) {
        (Some(os), None) => {
            properties.insert("$os_name".to_string(), os.clone());
        }
        (None, Some(os_name)) => {
            properties.insert("$os".to_string(), os_name.clone());
        }
        // Both present or both absent: nothing to mirror.
        _ => {}
    }
}

/// Return any locally computable property overrides (non-cohort properties).
/// This returns the subset of overrides that can be computed locally, even if not all flag properties are overridden.
pub fn locally_computable_property_overrides(
    property_overrides: &Option<HashMap<String, Value>>,
    property_filters: &[PropertyFilter],
) -> Option<HashMap<String, Value>> {
    let overrides = property_overrides.as_ref()?;

    // Early return if flag has cohort filters - these require DB lookup
    if has_cohort_filters(property_filters) {
        return None;
    }

    // Only return overrides if they're useful for this flag
    if are_overrides_useful_for_flag(overrides, property_filters) {
        Some(overrides.clone())
    } else {
        None
    }
}

/// Checks if any property filters involve cohorts that require database lookup
fn has_cohort_filters(property_filters: &[PropertyFilter]) -> bool {
    property_filters.iter().any(|prop| prop.is_cohort())
}

/// Determines if the provided overrides contain properties that the flag actually needs
fn are_overrides_useful_for_flag(
    overrides: &HashMap<String, Value>,
    property_filters: &[PropertyFilter],
) -> bool {
    // If flag doesn't need any properties, overrides aren't useful
    if property_filters.is_empty() {
        return false;
    }

    // Check if overrides contain at least one property the flag needs.
    // Use `lookup_key_for` so PersonMetadata filters match on the sentinel-prefixed key rather
    // than the raw key — see the note on `requires_db_property`.
    property_filters.iter().any(|filter| {
        overrides
            .contains_key(crate::properties::property_matching::lookup_key_for(filter).as_ref())
    })
}

/// Classifies whether a FlagError is worth retrying.
///
/// Timeouts are not retried. A second attempt could wait the full acquire and statement timeouts
/// again, which pushes the call past the request timeout. A foreign key violation is retried
/// because it means that a person was deleted during a hash key override write.
pub(crate) fn should_retry_on_error(error: &FlagError) -> bool {
    matches!(
        classify_db_error(error),
        Some(("foreign_key" | "transient", _))
    )
}

/// Check if a FlagError contains a foreign key constraint violation
pub(crate) fn flag_error_is_foreign_key_constraint(error: &FlagError) -> bool {
    match error {
        FlagError::DatabaseError(sqlx_error, _) => {
            common_database::is_foreign_key_constraint_error(sqlx_error)
        }
        _ => false,
    }
}

/// Maps a database-related FlagError to its `(error_type, timeout_subtype)` metric labels,
/// or None for errors that aren't tracked.
pub(crate) fn classify_db_error(error: &FlagError) -> Option<(&'static str, Option<&str>)> {
    let labels = match error {
        FlagError::DatabaseError(sqlx_error, _) => {
            // is_transient_error also accepts the statement timeout 57014. The timeout check
            // therefore runs first, so should_retry_on_error does not retry a timeout.
            let err_type = if common_database::is_foreign_key_constraint_error(sqlx_error) {
                "foreign_key"
            } else if common_database::is_timeout_error(sqlx_error) {
                "timeout"
            } else if common_database::is_transient_error(sqlx_error) {
                "transient"
            } else {
                // Errors reaching this arm were built with context, bypassing
                // From<sqlx::Error>; transient/timeout ones are caught above, so
                // everything left here is genuinely unknown.
                "unknown"
            };
            (err_type, None)
        }
        // Transient faults propagated via `?` and connection-acquisition failures arrive
        // pre-classified with no raw error attached. Without this arm they fall through
        // and vanish from FLAG_DATABASE_ERROR_COUNTER.
        FlagError::DatabaseUnavailable => ("transient", None),
        FlagError::TimeoutError(timeout_type) => {
            let subtype = timeout_type.as_ref().map(|s| s.as_str());
            ("timeout", subtype)
        }
        _ => return None, // Only track database-related errors
    };

    Some(labels)
}

pub(crate) fn track_db_error(
    error_type: &str,
    timeout_subtype: Option<&str>,
    operation: &str,
    retried: bool,
) {
    let mut labels = vec![
        ("error_type".to_string(), error_type.to_string()),
        ("operation".to_string(), operation.to_string()),
        ("retried".to_string(), retried.to_string()),
    ];

    // Add timeout subtype if available
    if let Some(subtype) = timeout_subtype {
        labels.push(("timeout_type".to_string(), subtype.to_string()));
    }

    common_metrics::inc(FLAG_DATABASE_ERROR_COUNTER, &labels, 1);
}

pub(crate) fn track_unretried_db_error(error: &FlagError, operation: &str) {
    if let Some((error_type, timeout_subtype)) = classify_db_error(error) {
        track_db_error(error_type, timeout_subtype, operation, false);
    }
}

/// `operation` label values for persons DB calls. The deadline wrapper in `flag_matching.rs`
/// and the call itself both count errors in `flags_database_error_total` under this label.
/// A mismatched literal splits one operation's errors into two series and fails nothing.
pub(crate) mod db_operations {
    pub const SHOULD_WRITE_HASH_KEY_OVERRIDE: &str = "should_write_hash_key_override";
    pub const SET_HASH_KEY_OVERRIDES: &str = "set_hash_key_overrides";
    pub const GET_HASH_KEY_OVERRIDES: &str = "get_hash_key_overrides";
    pub const FETCH_PROPERTIES: &str = "fetch_properties";
    pub const FETCH_GROUP_TYPE_MAPPING: &str = "fetch_group_type_mapping";
}

// Attempts to match a flag condition filter that depends on another flag
// evaluation result to a flag evaluation result
pub fn match_flag_value_to_flag_filter(
    filter: &PropertyFilter,
    flag_evaluation_results: &HashMap<FeatureFlagId, FlagValue>,
) -> bool {
    // Flag dependencies must use the flag_evaluates_to operator
    if filter.operator != Some(OperatorType::FlagEvaluatesTo) {
        tracing::error!(
            "Flag filter operator for property type Flag must be `flag_evaluates_to`, skipping flag value matching: {:?}",
            filter
        );
        return false;
    }

    let Some(flag_id) = filter.get_feature_flag_id() else {
        return false;
    };

    let Some(flag_value) = flag_evaluation_results.get(&flag_id) else {
        return false;
    };

    match filter.value {
        Some(Value::Bool(true)) => flag_value != &FlagValue::Boolean(false),
        Some(Value::Bool(false)) => flag_value == &FlagValue::Boolean(false),
        Some(Value::String(ref s)) => {
            matches!(flag_value, FlagValue::String(flag_str) if flag_str == s)
        }
        _ => false,
    }
}

/// Returns the flag this filter depends on when that flag failed earlier in this request.
/// A flag with a recorded result never counts. An unsupported flag fails, but it is
/// pre-seeded `false`, so its dependents still read it as false. A malformed filter never
/// counts either, because `match_flag_value_to_flag_filter` rejects it for every value.
pub fn failed_flag_dependency(
    filter: &PropertyFilter,
    flag_evaluation_results: &HashMap<FeatureFlagId, FlagValue>,
    failed_flag_ids: &HashSet<FeatureFlagId>,
) -> Option<FeatureFlagId> {
    if failed_flag_ids.is_empty()
        || filter.operator != Some(OperatorType::FlagEvaluatesTo)
        || !matches!(filter.value, Some(Value::Bool(_) | Value::String(_)))
    {
        return None;
    }
    let flag_id = filter.get_feature_flag_id()?;
    (!flag_evaluation_results.contains_key(&flag_id) && failed_flag_ids.contains(&flag_id))
        .then_some(flag_id)
}

#[cfg(test)]
mod tests {
    use rstest::rstest;
    use serde_json::json;

    use crate::properties::property_models::{OperatorType, PropertyFilter, PropertyType};

    use super::*;

    #[rstest]
    #[case("some_distinct_id", 0.7270002403585725)]
    #[case("test-identifier", 0.4493881716040236)]
    #[case("example_id", 0.9402003475831224)]
    #[case("example_id2", 0.6292740389966519)]
    #[tokio::test]
    async fn test_calculate_hash(#[case] hashed_identifier: &str, #[case] expected_hash: f64) {
        let hash = calculate_hash("holdout-", hashed_identifier, "").unwrap();
        assert!(
            (hash - expected_hash).abs() < f64::EPSILON,
            "Hash {hash} should equal expected value {expected_hash} within floating point precision"
        );
    }

    #[tokio::test]
    async fn test_overrides_locally_computable() {
        let overrides = Some(HashMap::from([
            ("email".to_string(), json!("test@example.com")),
            ("age".to_string(), json!(30)),
        ]));

        // Test case 1: No cohort properties - should return overrides
        let property_filters = vec![
            PropertyFilter {
                key: "email".to_string(),
                value: Some(json!("test@example.com")),
                operator: None,
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
            PropertyFilter {
                key: "age".to_string(),
                value: Some(json!(25)),
                operator: Some(OperatorType::Gte),
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
        ];

        let result = locally_computable_property_overrides(&overrides, &property_filters);
        assert!(result.is_some());

        // Test case 2: Property filters include cohort - should return None
        let property_filters_with_cohort = vec![
            PropertyFilter {
                key: "email".to_string(),
                value: Some(json!("test@example.com")),
                operator: None,
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
            PropertyFilter {
                key: "cohort".to_string(),
                value: Some(json!(1)),
                operator: None,
                prop_type: PropertyType::Cohort,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
        ];

        let result =
            locally_computable_property_overrides(&overrides, &property_filters_with_cohort);
        assert!(result.is_none());

        // Test case 3: Empty property filters - should return None (no properties needed)
        let empty_filters = vec![];
        let result = locally_computable_property_overrides(&overrides, &empty_filters);
        assert!(result.is_none());

        // Test case 4: Overrides contain some but not all properties from filters - should return None (no complete overlap)
        let property_filters_extra = vec![
            PropertyFilter {
                key: "email".to_string(),
                value: Some(json!("test@example.com")),
                operator: None,
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
            PropertyFilter {
                key: "missing_property".to_string(), // This property is NOT in overrides
                value: Some(json!("some_value")),
                operator: None,
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            },
        ];

        let result = locally_computable_property_overrides(&overrides, &property_filters_extra);
        assert!(result.is_some()); // Should return overrides because there's partial overlap (email)
        let returned_overrides = result.unwrap();
        assert!(returned_overrides.contains_key("email")); // email should be included
        assert!(returned_overrides.contains_key("age")); // age should also be included (all overrides returned)
        assert!(!returned_overrides.contains_key("missing_property")); // missing_property was not in original overrides
        assert_eq!(returned_overrides.len(), 2); // Both email and age should be returned
    }

    #[tokio::test]
    async fn test_person_property_overrides_bug_fix() {
        // This test specifically addresses the bug where person property overrides
        // were ignored if the flag didn't explicitly check for those properties.

        // Simulate sending an override for $feature_enrollment/discussions
        let overrides = Some(HashMap::from([
            ("$feature_enrollment/discussions".to_string(), json!(false)),
            ("email".to_string(), json!("user@example.com")),
        ]));

        // Simulate a flag that only checks for email, not $feature_enrollment/discussions
        let flag_property_filters = vec![PropertyFilter {
            key: "email".to_string(),
            value: Some(json!("user@example.com")),
            operator: Some(OperatorType::Exact),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        }];

        let result = locally_computable_property_overrides(&overrides, &flag_property_filters);
        assert!(result.is_some(), "Person property overrides should be returned even when flag doesn't check for all override properties");

        let returned_overrides = result.unwrap();
        assert_eq!(
            returned_overrides.get("$feature_enrollment/discussions"),
            Some(&json!(false)),
            "The $feature_enrollment/discussions override should be present"
        );
        assert_eq!(
            returned_overrides.get("email"),
            Some(&json!("user@example.com")),
            "The email override should be present"
        );
    }

    #[rstest]
    #[case("1", json!(true), FlagValue::Boolean(true), true)] // filter value true, flag_value is true, so true
    #[case("1", json!(true), FlagValue::Boolean(false), false)] // filter value true, flag_value is false, so false
    #[case("1", json!(true), FlagValue::String("some-variant".to_string()), true)]
    // filter value true, flag_value is "some-variant", so true (filter value true means flag value can be true or any variant)
    #[case("1", json!(true), FlagValue::String("other-variant".to_string()), true)] // filter value true, flag_value is "other-variant", so true (see above)
    #[case("1", json!(false), FlagValue::Boolean(false), true)] // filter value false, flag_value is false, so true
    #[case("1", json!(false), FlagValue::Boolean(true), false)] // filter value false, flag_value is true, so false
    #[case("1", json!(false), FlagValue::String("some-variant".to_string()), false)] // filter value false, flag_value is "some-variant", so false
    #[case("1", json!("some-variant"), FlagValue::String("some-variant".to_string()), true)] // flag value variant matches filter value variant, so true
    #[case("1", json!("some-variant"), FlagValue::String("other-variant".to_string()), false)] // flag value variant doesn't match filter value variant, so false
    #[case("1", json!("some-variant"), FlagValue::Boolean(true), false)] // even though flag value is true, it doesn't match the filter value variant, so false
    #[case("1", json!("some-variant"), FlagValue::Boolean(false), false)] // flag value is false and doesn't match the filter value variant, so false
    #[case("2", json!(true), FlagValue::Boolean(true), false)] // flag referenced by filter does not exist, so false
    #[tokio::test]
    async fn test_match_flag_filter_value(
        #[case] filter_flag_id: i32,
        #[case] filter_value: Value,
        #[case] flag_value: FlagValue,
        #[case] expected: bool,
    ) {
        let flag_evaluation_results = HashMap::from([(1, flag_value)]);

        let filter = PropertyFilter {
            key: filter_flag_id.to_string(),
            value: Some(filter_value),
            operator: Some(OperatorType::FlagEvaluatesTo),
            prop_type: PropertyType::Flag,
            negation: None,
            group_type_index: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        let result = match_flag_value_to_flag_filter(&filter, &flag_evaluation_results);
        assert_eq!(result, expected);
    }

    #[tokio::test]
    async fn test_match_flag_value_to_flag_filter_returns_false_if_operator_is_not_exact() {
        let flag_evaluation_results = HashMap::from([(1, FlagValue::Boolean(true))]);

        let filter = PropertyFilter {
            key: "1".to_string(),
            value: Some(json!(true)),
            operator: Some(OperatorType::Icontains),
            prop_type: PropertyType::Flag,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        let result = match_flag_value_to_flag_filter(&filter, &flag_evaluation_results);
        assert!(!result);
    }

    /// `common_database` has the same mock, but it is private to that crate's tests.
    #[derive(Debug)]
    struct MockDbError {
        code: &'static str,
    }

    impl std::fmt::Display for MockDbError {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            write!(f, "database error {}", self.code)
        }
    }

    impl std::error::Error for MockDbError {}

    impl sqlx::error::DatabaseError for MockDbError {
        fn message(&self) -> &str {
            "mock database error"
        }

        fn code(&self) -> Option<std::borrow::Cow<'_, str>> {
            Some(self.code.into())
        }

        fn as_error(&self) -> &(dyn std::error::Error + Send + Sync + 'static) {
            self
        }

        fn as_error_mut(&mut self) -> &mut (dyn std::error::Error + Send + Sync + 'static) {
            self
        }

        fn into_error(self: Box<Self>) -> Box<dyn std::error::Error + Send + Sync + 'static> {
            self
        }

        fn kind(&self) -> sqlx::error::ErrorKind {
            sqlx::error::ErrorKind::Other
        }
    }

    #[tokio::test]
    async fn test_should_retry_on_error() {
        use sqlx::Error as SqlxError;

        // PoolTimedOut goes through From<sqlx::Error> → is_timeout_error() → TimeoutError,
        // so it never arrives as DatabaseError in production. Verify the real conversion path.
        let pool_timeout: FlagError = SqlxError::PoolTimedOut.into();
        assert!(
            matches!(pool_timeout, FlagError::TimeoutError(Some(ref t)) if t == "pool_timeout")
        );
        assert!(!should_retry_on_error(&pool_timeout));

        let pool_closed_error = FlagError::DatabaseError(SqlxError::PoolClosed, None);
        assert!(should_retry_on_error(&pool_closed_error));

        let io_error = FlagError::DatabaseError(
            SqlxError::Io(std::io::Error::new(
                std::io::ErrorKind::ConnectionRefused,
                "connection refused",
            )),
            None,
        );
        assert!(should_retry_on_error(&io_error));

        // Test Protocol errors with connection issues
        let protocol_connection_error =
            FlagError::DatabaseError(SqlxError::Protocol("connection lost".to_string()), None);
        assert!(should_retry_on_error(&protocol_connection_error));

        let protocol_timeout_error =
            FlagError::DatabaseError(SqlxError::Protocol("operation timeout".to_string()), None);
        assert!(!should_retry_on_error(&protocol_timeout_error));

        let wrapped_statement_timeout = FlagError::DatabaseError(
            SqlxError::from(MockDbError { code: "57014" }),
            Some("Failed to fetch person data".to_string()),
        );
        assert!(!should_retry_on_error(&wrapped_statement_timeout));

        let foreign_key_violation: FlagError =
            SqlxError::from(MockDbError { code: "23503" }).into();
        assert!(flag_error_is_foreign_key_constraint(&foreign_key_violation));
        assert!(should_retry_on_error(&foreign_key_violation));

        // Test that configuration errors don't trigger retries
        let config_error = FlagError::DatabaseError(
            SqlxError::Configuration("invalid connection string".into()),
            None,
        );
        assert!(!should_retry_on_error(&config_error));

        let column_error = FlagError::DatabaseError(
            SqlxError::ColumnNotFound("missing_column".to_string()),
            None,
        );
        assert!(!should_retry_on_error(&column_error));

        // Test that other error types don't trigger retries
        let timeout_error_variant = FlagError::TimeoutError(None);
        assert!(!should_retry_on_error(&timeout_error_variant));

        let missing_id_error = FlagError::MissingDistinctId;
        assert!(!should_retry_on_error(&missing_id_error));

        let row_not_found_error = FlagError::RowNotFound;
        assert!(!should_retry_on_error(&row_not_found_error));

        // Transient errors propagated via From<sqlx::Error> arrive as DatabaseUnavailable
        // (a retryable 503); the retry loop must still retry them.
        let pool_closed_via_conversion: FlagError = SqlxError::PoolClosed.into();
        assert!(matches!(
            pool_closed_via_conversion,
            FlagError::DatabaseUnavailable
        ));
        assert!(should_retry_on_error(&pool_closed_via_conversion));
    }

    #[test]
    fn test_classify_db_error_covers_pre_classified_errors() {
        use sqlx::Error as SqlxError;

        // Transient sqlx errors now arrive pre-classified as DatabaseUnavailable. They must
        // still be tracked, or FLAG_DATABASE_ERROR_COUNTER loses the transient bucket during
        // exactly the DB blips it exists to surface.
        let transient_via_conversion: FlagError = SqlxError::PoolClosed.into();
        assert_eq!(
            classify_db_error(&transient_via_conversion),
            Some(("transient", None))
        );
        assert_eq!(
            classify_db_error(&FlagError::DatabaseUnavailable),
            Some(("transient", None))
        );

        // Errors built with context bypass From<sqlx::Error> and are classified from the
        // raw error they still carry.
        let contextual = FlagError::DatabaseError(
            SqlxError::ColumnNotFound("missing".to_string()),
            Some("Failed to fetch flags".to_string()),
        );
        assert_eq!(classify_db_error(&contextual), Some(("unknown", None)));

        let contextual_statement_timeout = FlagError::DatabaseError(
            SqlxError::from(MockDbError { code: "57014" }),
            Some("Failed to fetch person data".to_string()),
        );
        assert_eq!(
            classify_db_error(&contextual_statement_timeout),
            Some(("timeout", None))
        );

        let timeout = FlagError::TimeoutError(Some("pool_timeout".to_string()));
        assert_eq!(
            classify_db_error(&timeout),
            Some(("timeout", Some("pool_timeout")))
        );

        // Non-database errors stay untracked.
        assert_eq!(classify_db_error(&FlagError::MissingDistinctId), None);
    }

    #[test]
    fn test_populate_missing_initial_properties_adds_missing_initial_for_tracked_props() {
        let mut properties = HashMap::from([
            ("$browser".to_string(), json!("Chrome")),
            ("$os".to_string(), json!("iOS")),
            ("utm_source".to_string(), json!("google")),
            ("gclid".to_string(), json!("abc123")),
            ("regular_prop".to_string(), json!("value")),
        ]);

        populate_missing_initial_properties(&mut properties);

        // $-prefixed tracked properties get $initial_ versions
        assert_eq!(properties.get("$initial_browser"), Some(&json!("Chrome")));
        assert_eq!(properties.get("$initial_os"), Some(&json!("iOS")));
        // Non-$-prefixed tracked properties also get $initial_ versions
        assert_eq!(
            properties.get("$initial_utm_source"),
            Some(&json!("google"))
        );
        assert_eq!(properties.get("$initial_gclid"), Some(&json!("abc123")));
        // Original properties still exist
        assert_eq!(properties.get("$browser"), Some(&json!("Chrome")));
        assert_eq!(properties.get("$os"), Some(&json!("iOS")));
        assert_eq!(properties.get("utm_source"), Some(&json!("google")));
        // Regular props unchanged, no $initial_ created
        assert_eq!(properties.get("regular_prop"), Some(&json!("value")));
        assert!(!properties.contains_key("$initial_regular_prop"));
    }

    #[test]
    fn test_populate_missing_initial_properties_ignores_untracked_dollar_props() {
        let mut properties = HashMap::from([
            ("$session_id".to_string(), json!("sess_123")),
            ("$timestamp".to_string(), json!("2024-01-01")),
            ("$random_prop".to_string(), json!("value")),
        ]);

        populate_missing_initial_properties(&mut properties);

        // These $-prefixed props are NOT in PROPERTIES_WITH_INITIAL_TRACKING
        assert!(!properties.contains_key("$initial_session_id"));
        assert!(!properties.contains_key("$initial_timestamp"));
        assert!(!properties.contains_key("$initial_random_prop"));
        assert_eq!(properties.len(), 3);
    }

    #[test]
    fn test_populate_missing_initial_properties_preserves_existing_initial() {
        let mut properties = HashMap::from([
            ("$browser".to_string(), json!("Firefox")),
            ("$initial_browser".to_string(), json!("Chrome")), // Already exists with different value
        ]);

        populate_missing_initial_properties(&mut properties);

        // Existing $initial_ should NOT be overwritten
        assert_eq!(properties.get("$initial_browser"), Some(&json!("Chrome")));
        assert_eq!(properties.get("$browser"), Some(&json!("Firefox")));
    }

    #[test]
    fn test_populate_os_aliases_fills_os_from_os_name() {
        let mut properties = HashMap::from([("$os_name".to_string(), json!("Android"))]);

        populate_os_aliases(&mut properties);

        assert_eq!(properties.get("$os"), Some(&json!("Android")));
        assert_eq!(properties.get("$os_name"), Some(&json!("Android")));
    }

    #[test]
    fn test_populate_os_aliases_fills_os_name_from_os() {
        let mut properties = HashMap::from([("$os".to_string(), json!("iOS"))]);

        populate_os_aliases(&mut properties);

        assert_eq!(properties.get("$os_name"), Some(&json!("iOS")));
        assert_eq!(properties.get("$os"), Some(&json!("iOS")));
    }

    #[test]
    fn test_populate_os_aliases_preserves_both_when_present() {
        let mut properties = HashMap::from([
            ("$os".to_string(), json!("iOS")),
            ("$os_name".to_string(), json!("iPadOS")),
        ]);

        populate_os_aliases(&mut properties);

        // Neither value is overwritten when both keys already exist.
        assert_eq!(properties.get("$os"), Some(&json!("iOS")));
        assert_eq!(properties.get("$os_name"), Some(&json!("iPadOS")));
    }

    #[test]
    fn test_populate_os_aliases_noop_when_neither_present() {
        let mut properties = HashMap::from([("$browser".to_string(), json!("Chrome"))]);

        populate_os_aliases(&mut properties);

        assert!(!properties.contains_key("$os"));
        assert!(!properties.contains_key("$os_name"));
        assert_eq!(properties.len(), 1);
    }

    #[test]
    fn test_populate_os_aliases_then_initial_backfills_initial_os() {
        // Mobile person row carries only $os_name; the alias should let $initial_os
        // get backfilled by populate_missing_initial_properties.
        let mut properties = HashMap::from([("$os_name".to_string(), json!("Android"))]);

        populate_os_aliases(&mut properties);
        populate_missing_initial_properties(&mut properties);

        assert_eq!(properties.get("$os"), Some(&json!("Android")));
        assert_eq!(properties.get("$initial_os"), Some(&json!("Android")));
    }

    #[test]
    fn test_populate_missing_initial_properties_handles_campaign_properties() {
        let mut properties = HashMap::from([
            ("utm_source".to_string(), json!("newsletter")),
            ("utm_medium".to_string(), json!("email")),
            ("fbclid".to_string(), json!("fb_123")),
            ("msclkid".to_string(), json!("ms_456")),
        ]);

        populate_missing_initial_properties(&mut properties);

        assert_eq!(
            properties.get("$initial_utm_source"),
            Some(&json!("newsletter"))
        );
        assert_eq!(properties.get("$initial_utm_medium"), Some(&json!("email")));
        assert_eq!(properties.get("$initial_fbclid"), Some(&json!("fb_123")));
        assert_eq!(properties.get("$initial_msclkid"), Some(&json!("ms_456")));
    }

    #[test]
    fn test_populate_missing_initial_properties_empty_properties() {
        let mut properties = HashMap::new();

        populate_missing_initial_properties(&mut properties);

        assert!(properties.is_empty());
    }

    #[test]
    fn test_populate_missing_initial_properties_no_tracked_props() {
        let mut properties = HashMap::from([
            ("email".to_string(), json!("test@example.com")),
            ("name".to_string(), json!("Test User")),
            ("custom_prop".to_string(), json!("custom_value")),
        ]);

        populate_missing_initial_properties(&mut properties);

        // No changes should be made - none of these are tracked
        assert_eq!(properties.len(), 3);
        assert!(!properties.contains_key("$initial_email"));
        assert!(!properties.contains_key("$initial_name"));
    }
}
