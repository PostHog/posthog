use serde_json::Value;
use std::collections::HashMap;

use crate::cohorts::cohort_models::CohortId;
use crate::flags::flag_group_type_mapping::GroupTypeIndex;
use crate::flags::flag_models::FeatureFlagId;
use crate::properties::property_matching::{lookup_key_for, to_string_representation};
use crate::properties::property_models::{
    CompiledRegex, OperatorType, PropertyFilter, PropertyType,
};

impl PropertyFilter {
    /// Checks if the filter is a cohort filter
    pub fn is_cohort(&self) -> bool {
        self.prop_type == PropertyType::Cohort
    }

    /// Whether the cohort matcher honors this filter's operator.
    /// `cohort_filter_matches` applies `in` and `not_in`, reads an absent operator as
    /// `in`, and scores every other operator as a non-match. That matcher and every path that
    /// reports on a cohort filter's operator resolve through here, so they cannot drift apart.
    pub fn cohort_operator_is_supported(&self) -> bool {
        matches!(
            self.operator.unwrap_or(OperatorType::In),
            OperatorType::In | OperatorType::NotIn
        )
    }

    /// Returns the cohort id if the filter is a cohort filter, or None if it's not a cohort filter
    /// or if the value cannot be parsed as a cohort id.
    /// Handles both JSON number and string representations (Python serializes both).
    pub fn get_cohort_id(&self) -> Option<CohortId> {
        if !self.is_cohort() {
            return None;
        }
        self.value.as_ref().and_then(|value| match value {
            Value::Number(n) => n.as_i64().and_then(|id| CohortId::try_from(id).ok()),
            Value::String(s) => s.parse::<CohortId>().ok(),
            _ => None,
        })
    }

    /// Checks if the filter depends on a feature flag
    pub fn depends_on_feature_flag(&self) -> bool {
        self.prop_type == PropertyType::Flag
    }

    /// Returns the feature flag id if the filter depends on a feature flag, or None if it's not a feature flag filter
    /// or if the value cannot be parsed as a feature flag id
    pub fn get_feature_flag_id(&self) -> Option<FeatureFlagId> {
        if !self.depends_on_feature_flag() {
            return None;
        }
        self.key.parse::<FeatureFlagId>().ok()
    }

    /// The group type index a group filter reads at match time: the filter's explicit
    /// `group_type_index`, or the condition's effective aggregation index for legacy filters
    /// without one. `None` for non-group filters, and for group filters with no index in
    /// reach. Every path that routes a group filter to a property map or a fetch resolves
    /// through here, so they cannot drift apart.
    pub fn group_filter_index(
        &self,
        effective_aggregation: Option<GroupTypeIndex>,
    ) -> Option<GroupTypeIndex> {
        if self.prop_type != PropertyType::Group {
            return None;
        }
        self.group_type_index.or(effective_aggregation)
    }

    /// The group type index of the account that an account filter reads. The account is the
    /// group that the condition aggregates by, so this is the condition's effective aggregation
    /// index. `None` for non-account filters, and for account filters in a person-aggregated
    /// condition.
    pub fn account_filter_index(
        &self,
        effective_aggregation: Option<GroupTypeIndex>,
    ) -> Option<GroupTypeIndex> {
        if self.prop_type != PropertyType::AccountCustomProperty {
            return None;
        }
        effective_aggregation
    }

    /// Returns true if the filter requires DB properties to be evaluated.
    ///
    /// This is true if the filter key is not in the person property overrides, but only for non
    /// cohort, non flag and non account filters. An account filter reads its own fetch.
    ///
    /// The overrides hold person properties, so they can only satisfy a filter that reads the
    /// person property map. A group filter reads its own group's property map, which no person
    /// override populates, so a same-named person property says nothing about it. This method
    /// therefore always selects group filters; the batch preparation scan refines that with the
    /// request's group context instead — see `FeatureFlagMatcher::group_filter_needs_db_prep`.
    ///
    /// Uses `lookup_key_for` rather than the raw `self.key` so PersonMetadata filters check the
    /// sentinel-prefixed key (e.g. `__posthog_person_metadata__created_at`). Without this, an SDK
    /// caller sending a raw `created_at` in `person_properties` overrides would make this return
    /// `false`, skip the DB fetch, and let the filter fall through to operator defaults — silently
    /// bypassing the real persons-table value.
    pub fn requires_db_property(&self, person_property_overrides: &HashMap<String, Value>) -> bool {
        // Account filters read the account fetch. Person and group prep load nothing for them.
        if self.is_cohort()
            || self.depends_on_feature_flag()
            || self.prop_type == PropertyType::AccountCustomProperty
        {
            return false;
        }
        if self.prop_type == PropertyType::Group {
            return true;
        }
        !person_property_overrides.contains_key(lookup_key_for(self).as_ref())
    }

    /// Pre-compiles the regex pattern for Regex/NotRegex operators.
    /// - Non-regex operators: no-op (compiled_regex stays None)
    /// - Valid pattern: stores `CompiledRegex::Compiled`
    /// - Invalid pattern: stores `CompiledRegex::InvalidPattern`
    pub fn prepare_regex(&mut self) {
        if self.compiled_regex.is_some() {
            return;
        }
        let operator = self.operator.unwrap_or(OperatorType::Exact);
        if !matches!(operator, OperatorType::Regex | OperatorType::NotRegex) {
            return;
        }
        let pattern_str = match &self.value {
            Some(v) => to_string_representation(v),
            None => return,
        };
        self.compiled_regex = Some(CompiledRegex::new(&pattern_str));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mock;
    use crate::properties::property_models::OperatorType;
    use crate::utils::mock::MockInto;

    #[test]
    fn test_filter_requires_db_property_if_override_not_present() {
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "some_property".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));

        {
            // Wrong override.
            let overrides =
                HashMap::from([("not_cohort".to_string(), Value::String("value".to_string()))]);

            assert!(filter.requires_db_property(&overrides));
        }

        {
            // Correct override.
            let overrides = HashMap::from([(
                "some_property".to_string(),
                Value::String("value".to_string()),
            )]);

            assert!(!filter.requires_db_property(&overrides));
        }
    }

    #[test]
    fn test_person_metadata_requires_db_when_only_raw_key_overridden() {
        use crate::properties::property_matching::person_metadata_key;

        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "created_at".mock_into(), prop_type: PropertyType::PersonMetadata, operator: Some(OperatorType::IsDateAfter));

        // A raw `created_at` override (e.g. an SDK caller setting person_properties.created_at)
        // must NOT satisfy the check — the persons-table value is still required from the DB.
        let raw = HashMap::from([(
            "created_at".to_string(),
            Value::String("2024-01-01".to_string()),
        )]);
        assert!(filter.requires_db_property(&raw));

        // Only the sentinel-prefixed key (which the matcher actually reads) satisfies the check.
        let sentinel = HashMap::from([(
            person_metadata_key("created_at"),
            Value::String("2024-01-01".to_string()),
        )]);
        assert!(!filter.requires_db_property(&sentinel));
    }

    #[test]
    fn test_group_filter_requires_db_when_person_override_shares_its_key() {
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "tier".mock_into(), prop_type: PropertyType::Group, group_type_index: Some(1), operator: Some(OperatorType::Exact));

        // A person `tier` says nothing about the organization's `tier`, so the group's
        // properties still have to be fetched.
        let person_tier = HashMap::from([("tier".to_string(), Value::String("free".to_string()))]);
        assert!(filter.requires_db_property(&person_tier));
    }

    #[test]
    fn test_group_filter_index_resolves_explicit_index_then_aggregation() {
        let explicit = mock!(crate::properties::property_models::PropertyFilter, key: "tier".mock_into(), prop_type: PropertyType::Group, group_type_index: Some(2), operator: Some(OperatorType::Exact));
        assert_eq!(explicit.group_filter_index(Some(1)), Some(2));

        let legacy = mock!(crate::properties::property_models::PropertyFilter, key: "tier".mock_into(), prop_type: PropertyType::Group, operator: Some(OperatorType::Exact));
        assert_eq!(legacy.group_filter_index(Some(1)), Some(1));
        assert_eq!(legacy.group_filter_index(None), None);

        // A person filter never resolves to a group map, whatever the aggregation.
        let person = mock!(crate::properties::property_models::PropertyFilter, key: "tier".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));
        assert_eq!(person.group_filter_index(Some(1)), None);
    }

    #[test]
    fn test_filter_does_not_require_db_property_if_cohort_or_flag_filter() {
        // Cohort filter.
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "cohort".mock_into(), prop_type: PropertyType::Cohort, operator: Some(OperatorType::Exact));
        assert!(!filter.requires_db_property(&HashMap::new()));

        // Flag filter.
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "flag".mock_into(), prop_type: PropertyType::Flag, operator: Some(OperatorType::Exact));
        assert!(!filter.requires_db_property(&HashMap::new()));
    }

    #[test]
    fn test_is_cohort() {
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "cohort".mock_into(), prop_type: PropertyType::Cohort, operator: Some(OperatorType::Exact));
        assert!(filter.is_cohort());

        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "person".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));
        assert!(!filter.is_cohort());
    }

    fn cohort_filter_with(operator: Option<OperatorType>) -> PropertyFilter {
        PropertyFilter {
            key: "id".to_string(),
            value: Some(Value::Number(serde_json::Number::from(12345))),
            operator,
            prop_type: PropertyType::Cohort,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        }
    }

    #[test]
    fn test_cohort_operator_is_supported() {
        assert!(cohort_filter_with(Some(OperatorType::In)).cohort_operator_is_supported());
        assert!(cohort_filter_with(Some(OperatorType::NotIn)).cohort_operator_is_supported());
        // The matcher reads an absent operator as `in`, so it still honors the filter.
        assert!(cohort_filter_with(None).cohort_operator_is_supported());
        assert!(!cohort_filter_with(Some(OperatorType::Exact)).cohort_operator_is_supported());
        assert!(!cohort_filter_with(Some(OperatorType::IsNot)).cohort_operator_is_supported());
    }

    #[test]
    fn test_get_cohort_id() {
        let mut filter = mock!(crate::properties::property_models::PropertyFilter, key: "cohort".mock_into(), prop_type: PropertyType::Cohort, operator: Some(OperatorType::Exact));
        filter.value = Some(Value::Number(serde_json::Number::from(123)));

        assert_eq!(filter.get_cohort_id(), Some(123));

        // Non-cohort filter should return None
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "person".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));
        assert_eq!(filter.get_cohort_id(), None);

        // Cohort filter with string-encoded numeric value should return the id
        let mut filter = mock!(crate::properties::property_models::PropertyFilter, key: "cohort".mock_into(), prop_type: PropertyType::Cohort, operator: Some(OperatorType::Exact));
        filter.value = Some(Value::String("123".to_string()));
        assert_eq!(filter.get_cohort_id(), Some(123));

        // Cohort filter with non-numeric value should return None
        let mut filter = mock!(crate::properties::property_models::PropertyFilter, key: "cohort".mock_into(), prop_type: PropertyType::Cohort, operator: Some(OperatorType::Exact));
        filter.value = Some(Value::String("not_a_number".to_string()));
        assert_eq!(filter.get_cohort_id(), None);
    }

    #[test]
    fn test_depends_on_feature_flag() {
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "flag".mock_into(), prop_type: PropertyType::Flag, operator: Some(OperatorType::Exact));
        assert!(filter.depends_on_feature_flag());

        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "person".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));
        assert!(!filter.depends_on_feature_flag());
    }

    #[test]
    fn test_get_feature_flag_id() {
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "123".mock_into(), prop_type: PropertyType::Flag, operator: Some(OperatorType::Exact));
        assert_eq!(filter.get_feature_flag_id(), Some(123));

        // Non-flag filter should return None
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "person".mock_into(), prop_type: PropertyType::Person, operator: Some(OperatorType::Exact));
        assert_eq!(filter.get_feature_flag_id(), None);

        // Flag filter with non-numeric key should return None
        let filter = mock!(crate::properties::property_models::PropertyFilter, key: "not_a_number".mock_into(), prop_type: PropertyType::Flag, operator: Some(OperatorType::Exact));
        assert_eq!(filter.get_feature_flag_id(), None);
    }

    #[test]
    fn test_prepare_regex_compiles_valid_pattern() {
        let mut filter = PropertyFilter {
            key: "email".to_string(),
            value: Some(serde_json::json!(r"^user@.*\.com$")),
            operator: Some(OperatorType::Regex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        assert!(filter.compiled_regex.is_none());
        filter.prepare_regex();
        assert!(matches!(
            filter.compiled_regex,
            Some(CompiledRegex::Compiled(_))
        ));
    }

    #[test]
    fn test_prepare_regex_stores_invalid_for_bad_pattern() {
        let mut filter = PropertyFilter {
            key: "key".to_string(),
            value: Some(serde_json::json!("?*")),
            operator: Some(OperatorType::Regex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        filter.prepare_regex();
        assert!(matches!(
            filter.compiled_regex,
            Some(CompiledRegex::InvalidPattern)
        ));
    }

    #[test]
    fn test_prepare_regex_noop_for_non_regex_operator() {
        let mut filter = PropertyFilter {
            key: "key".to_string(),
            value: Some(serde_json::json!("value")),
            operator: Some(OperatorType::Exact),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        filter.prepare_regex();
        assert!(filter.compiled_regex.is_none());
    }

    #[test]
    fn test_invalid_pattern_returns_false_for_both_regex_and_not_regex() {
        use crate::properties::property_matching::{match_property, PropertyMatchingContext};

        let props = HashMap::from([("email".to_string(), serde_json::json!("user@example.com"))]);

        let mut regex_filter = PropertyFilter {
            key: "email".to_string(),
            value: Some(serde_json::json!("?*")),
            operator: Some(OperatorType::Regex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };
        regex_filter.prepare_regex();
        assert!(matches!(
            regex_filter.compiled_regex,
            Some(CompiledRegex::InvalidPattern)
        ));
        assert_eq!(
            match_property(
                &regex_filter,
                &props,
                false,
                PropertyMatchingContext::new(chrono_tz::Tz::UTC, false),
            ),
            Ok(false)
        );

        let mut not_regex_filter = PropertyFilter {
            key: "email".to_string(),
            value: Some(serde_json::json!("?*")),
            operator: Some(OperatorType::NotRegex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };
        not_regex_filter.prepare_regex();
        assert!(matches!(
            not_regex_filter.compiled_regex,
            Some(CompiledRegex::InvalidPattern)
        ));
        // InvalidPattern returns Ok(false) for NotRegex too — matches existing
        // on-the-fly behavior where a failed compilation returns Ok(false)
        // regardless of operator.
        assert_eq!(
            match_property(
                &not_regex_filter,
                &props,
                false,
                PropertyMatchingContext::new(chrono_tz::Tz::UTC, false),
            ),
            Ok(false)
        );
    }

    #[test]
    fn test_prepare_regex_noop_when_value_is_none() {
        let mut filter = PropertyFilter {
            key: "email".to_string(),
            value: None,
            operator: Some(OperatorType::Regex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        filter.prepare_regex();
        // None value means no pattern to compile — compiled_regex stays None,
        // which falls through to the on-the-fly path in match_property().
        assert!(filter.compiled_regex.is_none());
    }

    #[test]
    fn test_prepare_regex_is_idempotent() {
        let mut filter = PropertyFilter {
            key: "email".to_string(),
            value: Some(serde_json::json!(r"^user@.*\.com$")),
            operator: Some(OperatorType::Regex),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };

        filter.prepare_regex();
        assert!(matches!(
            filter.compiled_regex,
            Some(CompiledRegex::Compiled(_))
        ));

        // Second call should be a no-op (early return on is_some())
        filter.prepare_regex();
        assert!(matches!(
            filter.compiled_regex,
            Some(CompiledRegex::Compiled(_))
        ));
    }

    use test_case::test_case;

    #[test_case(OperatorType::Regex, r"^user@.*\.com$", "user@example.com", Ok(true); "regex match")]
    #[test_case(OperatorType::Regex, r"^admin@", "user@example.com", Ok(false); "regex no match")]
    #[test_case(OperatorType::NotRegex, r"^admin@", "user@example.com", Ok(true); "not_regex match")]
    #[test_case(OperatorType::NotRegex, r"^user@.*\.com$", "user@example.com", Ok(false); "not_regex no match")]
    #[test_case(OperatorType::Regex, r"(a+)+$", "aaaaaaaaaaaaaaaaaaaaaaab", Ok(false); "backtrack-heavy regex")]
    fn test_precompiled_matches_same_as_on_the_fly(
        operator: OperatorType,
        pattern: &str,
        property_value: &str,
        expected: Result<bool, crate::properties::property_matching::FlagMatchingError>,
    ) {
        use crate::properties::property_matching::{match_property, PropertyMatchingContext};

        let props = HashMap::from([("key".to_string(), serde_json::json!(property_value))]);

        let filter_raw = PropertyFilter {
            key: "key".to_string(),
            value: Some(serde_json::json!(pattern)),
            operator: Some(operator),
            prop_type: PropertyType::Person,
            group_type_index: None,
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        };
        let context = PropertyMatchingContext::new(chrono_tz::Tz::UTC, false);
        let result_raw = match_property(&filter_raw, &props, false, context);

        let mut filter_compiled = filter_raw.clone();
        filter_compiled.prepare_regex();
        let result_compiled = match_property(&filter_compiled, &props, false, context);

        assert_eq!(result_raw, result_compiled);
        assert_eq!(result_compiled, expected);
    }
}
