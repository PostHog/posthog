#[cfg(test)]
mod tests {
    use async_trait::async_trait;
    use chrono::Utc;
    use common_types::TeamId;
    use serde_json::json;
    use std::collections::{HashMap, HashSet};
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::Arc;
    use std::time::Duration;
    use uuid::Uuid;

    use crate::{
        api::{
            errors::FlagError,
            types::{FlagValue, FlagsResponse, LegacyFlagsResponse},
        },
        cohorts::{
            cohort_cache_manager::CohortCacheManager,
            cohort_models::{Cohort, CohortId, CohortType, MembershipStampPolicy},
            membership::{CohortMembershipError, CohortMembershipProvider},
        },
        database::PostgresRouter,
        flags::{
            config_format::decode_filters,
            feature_flag_list::PreparedFlags,
            flag_group_type_mapping::{GroupTypeCacheManager, GroupTypeMapping},
            flag_match_reason::FeatureFlagMatchReason,
            flag_matching::{
                FeatureFlagMatch, FeatureFlagMatcher, HashKeyOverrideLookupResult, PropertyContext,
            },
            flag_matching_utils::{
                get_fetch_calls_count, get_hash_key_override_lookup_count, reset_fetch_calls_count,
                reset_hash_key_override_lookup_count, set_feature_flag_hash_key_overrides,
            },
            flag_models::{
                EvaluationMetadata, FeatureFlag, FeatureFlagList, FlagFilters, FlagPropertyGroup,
                Holdout, MultivariateFlagOptions, MultivariateFlagVariant,
            },
            flag_request::{FlagRequest, KnownAbsentProperties},
        },
        handler::canonical_log::{run_with_canonical_log, FlagsCanonicalLogLine},
        metrics::consts::{FLAG_DATABASE_ERROR_COUNTER, FLAG_DB_PREP_DURATION_MS},
        mock,
        properties::property_models::{OperatorType, PropertyFilter, PropertyType},
        utils::{
            graph_utils::PrecomputedDependencyGraph,
            mock::MockInto,
            test_utils::{
                counter_total, failing_group_type_cache, flag_list_with_metadata,
                mock_group_type_cache, setup_invalid_pg_client, CountingFailingClient,
                StalledPgClient, TestContext,
            },
        },
    };
    use metrics_util::debugging::{DebugValue, DebuggingRecorder, Snapshotter};

    fn empty_group_type_cache() -> Arc<GroupTypeCacheManager> {
        mock_group_type_cache(HashMap::new())
    }

    /// Sets up a fresh team and a `FeatureFlagMatcher` for it, returning the
    /// owning `TestContext` (keeps DB connections alive), the matcher, and the
    /// team id for building flags. Use when a test needs a single matcher with
    /// the default empty group-type cache.
    async fn matcher_for_team(distinct_id: &str) -> (TestContext, FeatureFlagMatcher, TeamId) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let team_id = team.id;
        let matcher = FeatureFlagMatcher::new(
            distinct_id.to_string(),
            None,
            team_id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        (context, matcher, team_id)
    }

    #[tokio::test]
    async fn test_fetch_properties_from_pg_to_match() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        let distinct_id = "user_distinct_id".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), None)
            .await
            .expect("Failed to insert person");

        let not_matching_distinct_id = "not_matching_distinct_id".to_string();
        context
            .insert_person(
                team.id,
                not_matching_distinct_id.clone(),
                Some(json!({ "email": "a@x.com"})),
            )
            .await
            .expect("Failed to insert person");

        let flag: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "flag1",
                "key": "flag1",
                "active": true,
                "filters": {
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "email",
                                    "value": "a@b.com",
                                    "type": "person"
                                }
                            ],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Matcher for a matching distinct_id
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let match_result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(match_result.matches);
        assert_eq!(match_result.variant, None);

        // Matcher for a non-matching distinct_id
        let router2 = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            not_matching_distinct_id.clone(),
            None, // device_id
            team.id,
            router2,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let match_result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(!match_result.matches);
        assert_eq!(match_result.variant, None);

        // Matcher for a distinct_id that does not exist
        let router3 = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "other_distinct_id".to_string(),
            None, // device_id
            team.id,
            router3,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let match_result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // Expecting false for non-existent distinct_id
        assert!(!match_result.matches);
    }

    #[tokio::test]
    async fn test_person_property_overrides() {
        let (_context, mut matcher, team_id) = matcher_for_team("test_user").await;

        let flag = mock!(FeatureFlag,
            team_id: team_id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("override@example.com")),
                operator: None
            ).mock_into()
        );

        let overrides = HashMap::from([("email".to_string(), json!("override@example.com"))]);

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();
        assert!(!result.errors_while_computing_flags);
        assert_eq!(
            result.flags.get("test_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
    }

    // The injected `distinct_id` case passes `Some(HashMap::new())` so the
    // only way the override can be populated is the matcher's own injection
    // of `self.distinct_id`.
    #[rstest::rstest]
    #[case::injected_from_request("request_only_user", "request_only_user", None)]
    #[case::explicit_override_wins("request_user", "explicit_user", Some("explicit_user"))]
    #[tokio::test]
    async fn test_distinct_id_flag_matches_locally(
        #[case] matcher_distinct_id: &str,
        #[case] flag_value: &str,
        #[case] explicit_override: Option<&str>,
    ) {
        let (_context, mut matcher, team_id) = matcher_for_team(matcher_distinct_id).await;

        let flag = mock!(FeatureFlag,
            team_id: team_id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "distinct_id".mock_into(),
                value: Some(json!(flag_value)),
                operator: Some(OperatorType::Exact),
                prop_type: PropertyType::Person
            ).mock_into()
        );

        let overrides = match explicit_override {
            Some(value) => HashMap::from([("distinct_id".to_string(), json!(value))]),
            None => HashMap::new(),
        };

        reset_fetch_calls_count();

        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                Some(overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert_eq!(
            result.flags.get("test_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
        assert_eq!(
            get_fetch_calls_count(),
            0,
            "distinct_id-only filter should evaluate without a DB property fetch"
        );
    }

    #[tokio::test]
    async fn test_person_only_flags_succeed_without_group_type_mappings() {
        // The matcher's default empty group-type cache means no group type
        // mappings are initialized — this should not cause an error for
        // person-only flags.
        let (_context, mut matcher, team_id) = matcher_for_team("test_user").await;

        let flag = mock!(FeatureFlag,
            team_id: team_id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("test@example.com")),
                operator: None
            ).mock_into()
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(HashMap::from([(
                    "email".to_string(),
                    json!("test@example.com"),
                )])),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();
        assert!(
            !result.errors_while_computing_flags,
            "Person-only flag evaluation should not error when group type mappings are uninitialized"
        );
        assert_eq!(
            result.flags.get("test_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
    }

    #[tokio::test]
    async fn test_mixed_person_and_group_flags_succeed_without_group_type_mappings() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let person_flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "person_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("test@example.com")),
                operator: None
            ).mock_into()
        );

        let group_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "group_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "name".to_string(),
                        value: Some(json!("Acme")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(0),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(0),
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // No group type mappings initialized — person flags in a mixed batch
        // should still evaluate successfully
        let groups = HashMap::from([("project".to_string(), json!("proj-1"))]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            Some(groups),
        );

        let flags = flag_list_with_metadata(vec![person_flag.clone(), group_flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(HashMap::from([(
                    "email".to_string(),
                    json!("test@example.com"),
                )])),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(
            !result.errors_while_computing_flags,
            "Missing group type mappings should not cause errors for person flags in a mixed batch"
        );
        assert_eq!(
            result.flags.get("person_flag").unwrap().to_value(),
            FlagValue::Boolean(true),
        );
        // Group flag evaluates with empty group properties, so it won't match
        assert_eq!(
            result.flags.get("group_flag").unwrap().to_value(),
            FlagValue::Boolean(false),
        );
    }

    #[tokio::test]
    async fn test_group_property_overrides() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "industry".to_string(),
                        value: Some(json!("tech")),
                        operator: None,
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);

        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                ("industry".to_string(), json!("tech")),
                ("$group_key".to_string(), json!("org_123")),
            ]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                None,
                Some(group_overrides),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let legacy_response = LegacyFlagsResponse::from_response(result);
        assert!(!legacy_response.errors_while_computing_flags);
        assert_eq!(
            legacy_response.feature_flags.get("test_flag"),
            Some(&FlagValue::Boolean(true))
        );
    }

    /// Regression test: detailed condition analysis must resolve a group-typed filter
    /// against the group's properties, not the person's, through the full
    /// `evaluate_all_feature_flags` -> `process_flag_result` -> `merged_group_properties_for_flag`
    /// wiring (not just `FlagDetails::build_condition_analysis` in isolation).
    #[tokio::test]
    async fn test_detailed_analysis_resolves_group_filters_against_group_properties() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![
                        mock!(PropertyFilter,
                            key: "plan".mock_into(),
                            value: Some(json!("pro")),
                            prop_type: PropertyType::Person
                        ),
                        mock!(PropertyFilter,
                            key: "industry".mock_into(),
                            value: Some(json!("tech")),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1)
                        ),
                    ]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);

        // The person carries a conflicting `industry` value; it must not leak into the
        // group-typed condition's analysis.
        let person_overrides = HashMap::from([
            ("plan".to_string(), json!("pro")),
            ("industry".to_string(), json!("finance")),
        ]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([("industry".to_string(), json!("tech"))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        )
        .with_detailed_analysis(true);

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                Some(group_overrides),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        let flag_details = result.flags.get("test_flag").unwrap();
        assert_eq!(flag_details.to_value(), FlagValue::Boolean(true));

        let conditions = flag_details
            .conditions
            .as_ref()
            .expect("detailed_analysis(true) should populate conditions");
        assert_eq!(conditions.len(), 1);
        let properties = &conditions[0].properties;
        assert_eq!(properties.len(), 2);

        let plan_analysis = properties.iter().find(|p| p.key == "plan").unwrap();
        assert!(plan_analysis.matched);
        assert_eq!(plan_analysis.actual_value, Some(json!("pro")));

        let industry_analysis = properties.iter().find(|p| p.key == "industry").unwrap();
        assert!(
            industry_analysis.matched,
            "group-typed filter should resolve against group properties, not the person's"
        );
        assert_eq!(industry_analysis.actual_value, Some(json!("tech")));
    }

    /// `match_property` cannot evaluate a cohort filter, so a winning condition used to claim its
    /// own properties did not match. The cohort is dynamic on purpose, because the evaluation state
    /// caches static and realtime memberships only.
    #[tokio::test]
    async fn test_detailed_analysis_resolves_cohort_filters_against_cohort_membership() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "plan",
                                "type": "person",
                                "value": "enterprise",
                                "negation": false,
                                "operator": "exact"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        context
            .insert_person(
                team.id,
                "cohort_member".to_string(),
                Some(json!({"plan": "enterprise"})),
            )
            .await
            .unwrap();
        context
            .insert_person(
                team.id,
                "non_member".to_string(),
                Some(json!({"plan": "free"})),
            )
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                non_v1: None,
                extra: Default::default(),
            }
        );

        for (distinct_id, is_member) in [("cohort_member", true), ("non_member", false)] {
            let mut matcher = FeatureFlagMatcher::new(
                distinct_id.to_string(),
                None, // device_id
                team.id,
                context.create_postgres_router(),
                cohort_cache.clone(),
                empty_group_type_cache(),
                None,
            )
            .with_detailed_analysis(true);

            let flags = flag_list_with_metadata(vec![flag.clone()]);
            let result = matcher
                .evaluate_all_feature_flags(flags, None, None, None, Uuid::new_v4(), None, false)
                .await
                .unwrap();

            assert!(!result.errors_while_computing_flags);
            let flag_details = result.flags.get("test_flag").unwrap();
            assert_eq!(flag_details.to_value(), FlagValue::Boolean(is_member));

            let conditions = flag_details
                .conditions
                .as_ref()
                .expect("detailed_analysis(true) should populate conditions");
            assert_eq!(conditions.len(), 1);

            assert_eq!(conditions[0].matched, is_member, "user {distinct_id}");
            assert_eq!(
                conditions[0].properties_matched, is_member,
                "user {distinct_id}"
            );

            // A member's condition explanation must agree with the MATCHED badge.
            let expected_condition = if is_member {
                "Condition 1 matched and passed 100% rollout"
            } else {
                "Condition 1 did not match properties"
            };
            assert_eq!(
                conditions[0].explanation, expected_condition,
                "user {distinct_id}"
            );

            let properties = &conditions[0].properties;
            assert_eq!(properties.len(), 1);
            assert_eq!(properties[0].matched, is_member, "user {distinct_id}");
            let expected = if is_member {
                format!("Person is in cohort {}", cohort_row.id)
            } else {
                format!("Person is not in cohort {}", cohort_row.id)
            };
            assert_eq!(properties[0].explanation, expected, "user {distinct_id}");
        }
    }

    /// Helper to create a dependency filter for flag-depends-on-flag patterns.
    fn dep_filter(flag_id: i32, value: FlagValue) -> PropertyFilter {
        mock!(crate::properties::property_models::PropertyFilter,
            key: flag_id.to_string(),
            value: Some(json!(value)),
            operator: Some(OperatorType::FlagEvaluatesTo),
            prop_type: PropertyType::Flag
        )
    }

    #[tokio::test]
    async fn test_flags_that_depends_on_other_boolean_flag() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let leaf_flag = mock!(FeatureFlag,
            id: 23,
            team_id: team.id,
            key: "leaf_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("override@example.com"))
            ).mock_into()
        );
        let independent_flag = mock!(FeatureFlag,
            id: 99,
            team_id: team.id,
            key: "independent_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("override@example.com"))
            ).mock_into()
        );
        let parent_flag = mock!(FeatureFlag,
            id: 42,
            team_id: team.id,
            key: "parent_flag".mock_into(),
            filters: dep_filter(leaf_flag.id, FlagValue::Boolean(true)).mock_into()
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![
            independent_flag.clone(),
            leaf_flag.clone(),
            parent_flag.clone(),
        ]);

        {
            let overrides = HashMap::from([("email".to_string(), json!("override@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("independent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            assert!(!result.flags.contains_key("cycle_start_flag"));
            assert!(!result.flags.contains_key("cycle_middle_flag"));
            assert!(!result.flags.contains_key("cycle_node"));
            assert!(!result.flags.contains_key("missing_dependency_flag"));
        }
        {
            // Leaf flag evaluates to false
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    None,
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("independent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert!(!result.flags.contains_key("cycle_start_flag"));
            assert!(!result.flags.contains_key("cycle_middle_flag"));
            assert!(!result.flags.contains_key("cycle_node"));
            assert!(!result.flags.contains_key("missing_dependency_flag"));
        }
    }

    #[tokio::test]
    async fn test_flags_that_depends_on_other_multivariate_flag_variant_match() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let leaf_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "leaf_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("control@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: Some("control".to_string()),
                        ..Default::default()
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: Some("test".to_string()),
                        ..Default::default()
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: Some("other".to_string()),
                        ..Default::default()
                    },
                ],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: None,
                            key: "control".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: None,
                            key: "test".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: None,
                            key: "other".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let parent_flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "parent_flag".mock_into(),
            filters: dep_filter(leaf_flag.id, FlagValue::String("control".to_string())).mock_into()
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let flags = flag_list_with_metadata(vec![leaf_flag.clone(), parent_flag.clone()]);

        {
            let overrides = HashMap::from([("email".to_string(), json!("control@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::String("control".to_string())
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
        }
        {
            let overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::String("test".to_string())
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
        }
        {
            let overrides = HashMap::from([("email".to_string(), json!("random@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::String("other".to_string())
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
        }
    }

    #[tokio::test]
    async fn test_flags_with_deep_dependency_tree_only_calls_db_once_total() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let _person_id = context
            .insert_person(
                team.id,
                "test_user_distinct_id".to_string(),
                Some(json!({ "email": "email-in-db@example.com", "is-cool": true })),
            )
            .await
            .unwrap();

        let leaf_flag = mock!(FeatureFlag,
            id: 23,
            team_id: team.id,
            key: "leaf_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "is-cool".mock_into(),
                value: Some(json!(true))
            ).mock_into()
        );
        let independent_flag = mock!(FeatureFlag,
            id: 99,
            team_id: team.id,
            key: "independent_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("email-not-in-db@example.com"))
            ).mock_into()
        );
        let intermediate_flag = mock!(FeatureFlag,
            id: 43,
            team_id: team.id,
            key: "intermediate_flag".mock_into(),
            filters: vec![
                mock!(crate::properties::property_models::PropertyFilter,
                    key: "email".mock_into(),
                    value: Some(json!("email-in-db@example.com"))
                ),
                mock!(crate::properties::property_models::PropertyFilter,
                    key: leaf_flag.id.to_string(),
                    value: Some(json!(true)),
                    operator: Some(OperatorType::FlagEvaluatesTo),
                    prop_type: PropertyType::Flag
                ),
            ].mock_into()
        );
        let parent_flag = mock!(FeatureFlag,
            id: 42,
            team_id: team.id,
            key: "parent_flag".mock_into(),
            filters: dep_filter(intermediate_flag.id, FlagValue::Boolean(true)).mock_into()
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user_distinct_id".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![
            independent_flag.clone(),
            leaf_flag.clone(),
            intermediate_flag.clone(),
            parent_flag.clone(),
        ]);

        reset_fetch_calls_count();

        let result = matcher
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();
        // Add this assertion to check the call count
        let fetch_calls = get_fetch_calls_count();
        assert_eq!(fetch_calls, 1, "Expected fetch_and_locally_cache_all_relevant_properties to be called exactly 1 time, but it was called {fetch_calls} times");
        assert_eq!(
            result.flags.get("leaf_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
        assert_eq!(
            result.flags.get("independent_flag").unwrap().to_value(),
            FlagValue::Boolean(false)
        );
        assert_eq!(
            result.flags.get("intermediate_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
        assert_eq!(
            result.flags.get("parent_flag").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
        assert!(!result.errors_while_computing_flags);
    }

    #[tokio::test]
    async fn test_flags_with_dependency_cycle_and_missing_dependency_still_evaluates_independent_flags(
    ) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let leaf_flag = mock!(FeatureFlag,
            id: 23,
            team_id: team.id,
            key: "leaf_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("override@example.com"))
            ).mock_into()
        );
        let independent_flag = mock!(FeatureFlag,
            id: 99,
            team_id: team.id,
            key: "independent_flag".mock_into(),
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("override@example.com"))
            ).mock_into()
        );
        let parent_flag = mock!(FeatureFlag,
            id: 42,
            team_id: team.id,
            key: "parent_flag".mock_into(),
            filters: dep_filter(leaf_flag.id, FlagValue::Boolean(true)).mock_into()
        );

        let cycle_node = mock!(FeatureFlag,
            id: 43,
            team_id: team.id,
            key: "self_referencing_flag".mock_into(),
            filters: dep_filter(44, FlagValue::Boolean(true)).mock_into()
        );

        let cycle_middle_flag = mock!(FeatureFlag,
            id: 44,
            team_id: team.id,
            key: "cycle_middle_flag".mock_into(),
            filters: dep_filter(45, FlagValue::Boolean(true)).mock_into()
        );

        let cycle_start_flag = mock!(FeatureFlag,
            id: 45,
            team_id: team.id,
            key: "cycle_start_flag".mock_into(),
            filters: dep_filter(43, FlagValue::Boolean(true)).mock_into()
        );

        let missing_dependency_flag = mock!(FeatureFlag,
            id: 46,
            team_id: team.id,
            key: "missing_dependency_flag".mock_into(),
            filters: dep_filter(999, FlagValue::Boolean(true)).mock_into()
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![
            independent_flag.clone(),
            leaf_flag.clone(),
            cycle_node.clone(),
            cycle_middle_flag.clone(),
            cycle_start_flag.clone(),
            parent_flag.clone(),
            missing_dependency_flag.clone(),
        ]);

        {
            // Leaf flag evaluates to true
            let overrides = HashMap::from([("email".to_string(), json!("override@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            // Cycle errors still cause errors_while_computing_flags to be true
            assert!(result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("independent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
            // Cycle nodes are removed from the graph
            assert!(!result.flags.contains_key("cycle_start_flag"));
            assert!(!result.flags.contains_key("cycle_middle_flag"));
            assert!(!result.flags.contains_key("cycle_node"));
            // Missing dependency flag is included with enabled=false (fail closed)
            let missing_dep_flag = result.flags.get("missing_dependency_flag").unwrap();
            assert!(!missing_dep_flag.enabled);
            assert_eq!(missing_dep_flag.reason.code, "missing_dependency");
        }
        {
            // Leaf flag evaluates to false
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    None,
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            // Cycle errors still cause errors_while_computing_flags to be true
            assert!(result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("independent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            // Cycle nodes are removed from the graph
            assert!(!result.flags.contains_key("cycle_start_flag"));
            assert!(!result.flags.contains_key("cycle_middle_flag"));
            assert!(!result.flags.contains_key("cycle_node"));
            // Missing dependency flag is included with enabled=false (fail closed)
            let missing_dep_flag = result.flags.get("missing_dependency_flag").unwrap();
            assert!(!missing_dep_flag.enabled);
            assert_eq!(missing_dep_flag.reason.code, "missing_dependency");
        }
    }

    #[rstest::rstest]
    #[case::flags_endpoint(false)]
    #[case::batch_endpoint(true)]
    #[tokio::test]
    async fn test_flags_depending_on_a_failed_flag_fail_only_when_their_answer_needs_it(
        #[case] batch_endpoint: bool,
    ) {
        let enabled_only_flag_keys = if batch_endpoint {
            HashSet::from(
                [
                    "dependent_with_pinned_variant_flag",
                    "dependent_on_pinned_variant_dependency_flag",
                ]
                .map(String::from),
            )
        } else {
            HashSet::new()
        };
        let failing_db = setup_invalid_pg_client().await;
        let router = PostgresRouter::new(
            failing_db.clone(),
            failing_db.clone(),
            failing_db.clone(),
            failing_db.clone(),
        );
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            router,
            Arc::new(CohortCacheManager::new(failing_db, None, None)),
            empty_group_type_cache(),
            None,
        )
        .with_enabled_only_flag_keys(enabled_only_flag_keys)
        .with_detailed_analysis(true);

        let rollout_flag = mock!(FeatureFlag, id: 1, key: "rollout_flag".mock_into());
        let person_flag = mock!(FeatureFlag,
            id: 2,
            key: "person_flag".mock_into(),
            filters: mock!(PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("user@example.com")),
                prop_type: PropertyType::Person
            ).mock_into()
        );
        let dependent_flag = mock!(FeatureFlag,
            id: 3,
            key: "dependent_flag".mock_into(),
            filters: dep_filter(person_flag.id, FlagValue::Boolean(true)).mock_into()
        );
        let dependent_with_catch_all_flag = mock!(FeatureFlag,
            id: 4,
            key: "dependent_with_catch_all_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(false))])
                    ),
                    mock!(FlagPropertyGroup),
                ]
            )
        );
        let transitive_dependent_flag = mock!(FeatureFlag,
            id: 5,
            key: "transitive_dependent_flag".mock_into(),
            filters: dep_filter(dependent_flag.id, FlagValue::Boolean(false)).mock_into()
        );
        let healthy_dependent_flag = mock!(FeatureFlag,
            id: 6,
            key: "healthy_dependent_flag".mock_into(),
            filters: dep_filter(rollout_flag.id, FlagValue::Boolean(true)).mock_into()
        );
        let catch_all_before_dependency_flag = mock!(FeatureFlag,
            id: 7,
            key: "catch_all_before_dependency_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup),
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))])
                    ),
                ]
            )
        );
        let dependent_out_of_rollout_flag = mock!(FeatureFlag,
            id: 8,
            key: "dependent_out_of_rollout_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup,
                    properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))]),
                    rollout_percentage: Some(0.0)
                )]
            )
        );
        // Every user hashes to "control", so an unpinned condition never returns "test".
        let control_for_everyone = || MultivariateFlagOptions {
            variants: vec![
                MultivariateFlagVariant {
                    key: "control".to_string(),
                    rollout_percentage: 100.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "test".to_string(),
                    rollout_percentage: 0.0,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };
        let pinned_test_then_control = || {
            mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))]),
                        variant: Some("test".to_string())
                    ),
                    mock!(FlagPropertyGroup),
                ],
                multivariate: Some(control_for_everyone())
            )
        };
        let dependent_with_pinned_variant_flag = mock!(FeatureFlag,
            id: 9,
            key: "dependent_with_pinned_variant_flag".mock_into(),
            filters: pinned_test_then_control()
        );
        let pinned_variant_dependency_flag = mock!(FeatureFlag,
            id: 17,
            key: "pinned_variant_dependency_flag".mock_into(),
            filters: pinned_test_then_control()
        );
        let dependent_on_pinned_variant_dependency_flag = mock!(FeatureFlag,
            id: 18,
            key: "dependent_on_pinned_variant_dependency_flag".mock_into(),
            filters: dep_filter(pinned_variant_dependency_flag.id, FlagValue::String("control".to_string())).mock_into()
        );
        let dependent_with_same_pinned_variant_flag = mock!(FeatureFlag,
            id: 11,
            key: "dependent_with_same_pinned_variant_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))]),
                        variant: Some("test".to_string())
                    ),
                    mock!(FlagPropertyGroup, variant: Some("test".to_string())),
                ],
                multivariate: Some(control_for_everyone())
            )
        );
        let dependent_stopping_early_flag = mock!(FeatureFlag,
            id: 12,
            key: "dependent_stopping_early_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))]),
                        rollout_percentage: Some(0.0)
                    ),
                    mock!(FlagPropertyGroup),
                ],
                early_exit: Some(true)
            )
        );
        let dependent_stopping_early_without_later_match_flag = mock!(FeatureFlag,
            id: 13,
            key: "dependent_stopping_early_without_later_match_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup,
                    properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))]),
                    rollout_percentage: Some(0.0)
                )],
                early_exit: Some(true)
            )
        );
        let dependent_with_early_exit_flag = mock!(FeatureFlag,
            id: 10,
            key: "dependent_with_early_exit_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))])
                    ),
                    mock!(FlagPropertyGroup, rollout_percentage: Some(0.0)),
                ],
                early_exit: Some(true)
            )
        );
        let dependent_on_variant_flag = mock!(FeatureFlag,
            id: 14,
            key: "dependent_on_variant_flag".mock_into(),
            filters: dep_filter(person_flag.id, FlagValue::String("test".to_string())).mock_into()
        );
        let dependent_with_hashed_variant_flag = mock!(FeatureFlag,
            id: 15,
            key: "dependent_with_hashed_variant_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![
                    mock!(FlagPropertyGroup,
                        properties: Some(vec![dep_filter(person_flag.id, FlagValue::Boolean(true))])
                    ),
                    mock!(FlagPropertyGroup, variant: Some("control".to_string())),
                ],
                multivariate: Some(control_for_everyone())
            )
        );
        let dependent_with_conflicting_filters_flag = mock!(FeatureFlag,
            id: 16,
            key: "dependent_with_conflicting_filters_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup,
                    properties: Some(vec![
                        dep_filter(person_flag.id, FlagValue::Boolean(true)),
                        dep_filter(person_flag.id, FlagValue::Boolean(false)),
                    ])
                )]
            )
        );
        let dependent_on_flag_and_its_variant_flag = mock!(FeatureFlag,
            id: 19,
            key: "dependent_on_flag_and_its_variant_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup,
                    properties: Some(vec![
                        dep_filter(person_flag.id, FlagValue::Boolean(true)),
                        dep_filter(person_flag.id, FlagValue::String("test".to_string())),
                    ])
                )]
            )
        );
        let mut flags = flag_list_with_metadata(vec![
            rollout_flag,
            person_flag,
            dependent_flag,
            dependent_with_catch_all_flag,
            transitive_dependent_flag,
            healthy_dependent_flag,
            catch_all_before_dependency_flag,
            dependent_out_of_rollout_flag,
            dependent_with_pinned_variant_flag,
            dependent_with_early_exit_flag,
            dependent_with_same_pinned_variant_flag,
            dependent_stopping_early_flag,
            dependent_stopping_early_without_later_match_flag,
            dependent_on_variant_flag,
            dependent_with_hashed_variant_flag,
            dependent_with_conflicting_filters_flag,
            pinned_variant_dependency_flag,
            dependent_on_pinned_variant_dependency_flag,
            dependent_on_flag_and_its_variant_flag,
        ]);
        // Preloaded cohorts keep the cohort definitions lookup off the failing pool.
        flags.cohorts = Some(Arc::from(Vec::new()));

        let result = matcher
            .evaluate_all_feature_flags(flags, None, None, None, Uuid::new_v4(), None, false)
            .await
            .unwrap();

        let mut settled = vec![
            ("rollout_flag", FlagValue::Boolean(true)),
            ("healthy_dependent_flag", FlagValue::Boolean(true)),
            ("dependent_with_catch_all_flag", FlagValue::Boolean(true)),
            ("catch_all_before_dependency_flag", FlagValue::Boolean(true)),
            ("dependent_out_of_rollout_flag", FlagValue::Boolean(false)),
            (
                "dependent_with_same_pinned_variant_flag",
                FlagValue::String("test".to_string()),
            ),
            (
                "dependent_stopping_early_without_later_match_flag",
                FlagValue::Boolean(false),
            ),
            (
                "dependent_with_hashed_variant_flag",
                FlagValue::String("control".to_string()),
            ),
            (
                "dependent_with_conflicting_filters_flag",
                FlagValue::Boolean(false),
            ),
        ];
        let mut failed = vec![
            "dependent_flag",
            "transitive_dependent_flag",
            "dependent_with_early_exit_flag",
            "dependent_stopping_early_flag",
            "dependent_on_variant_flag",
            "pinned_variant_dependency_flag",
            "dependent_on_pinned_variant_dependency_flag",
            "dependent_on_flag_and_its_variant_flag",
        ];
        if batch_endpoint {
            settled.push((
                "dependent_with_pinned_variant_flag",
                FlagValue::String("control".to_string()),
            ));
        } else {
            failed.push("dependent_with_pinned_variant_flag");
        }

        assert!(result.errors_while_computing_flags);
        for (key, value) in settled {
            assert!(!result.flags[key].failed, "{key}");
            assert_eq!(result.flags[key].to_value(), value, "{key}");
        }
        let stopped_early = &result.flags["dependent_stopping_early_without_later_match_flag"];
        assert_eq!(stopped_early.reason.code, "out_of_rollout_bound");
        assert_eq!(stopped_early.reason.condition_index, Some(0));
        assert_eq!(
            result.flags["person_flag"].reason.code,
            "timeout:pool_timeout"
        );
        for key in failed {
            let details = &result.flags[key];
            assert!(
                details.failed,
                "{key} must fail when a flag it depends on fails"
            );
            assert!(!details.enabled, "{key}");
            assert_eq!(details.reason.code, "dependency_failed", "{key}");
        }

        let dependency_row = |key: &str| {
            let conditions = result.flags[key].conditions.as_ref().unwrap();
            conditions[0].properties[0].clone()
        };
        let failed_dependency = dependency_row("dependent_with_catch_all_flag");
        assert_eq!(
            failed_dependency.explanation,
            "Flag dependency '2' failed to evaluate"
        );
        assert!(!failed_dependency.matched);
        assert_eq!(
            dependency_row("healthy_dependent_flag").explanation,
            "Flag dependency '1' satisfied the required value true"
        );
    }

    #[tokio::test]
    async fn test_flags_that_depends_on_other_multivariate_flag_boolean_match() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let leaf_flag = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            key: "leaf_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("control@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: Some("control".to_string()),
                        ..Default::default()
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: Some("test".to_string()),
                        ..Default::default()
                    },
                ],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: None,
                            key: "control".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: None,
                            key: "test".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let parent_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "parent_flag".mock_into(),
            filters: dep_filter(leaf_flag.id, FlagValue::Boolean(true)).mock_into() // KEY DIFFERENCE FROM PREVIOUS TEST
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let flags = flag_list_with_metadata(vec![leaf_flag.clone(), parent_flag.clone()]);

        {
            // Leaf flag evaluates to "control"
            let overrides = HashMap::from([("email".to_string(), json!("control@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::String("control".to_string())
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
        }
        {
            // Leaf flag evaluates to "test"
            let overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    Some(overrides),
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::String("test".to_string())
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(true)
            );
        }
        {
            // Leaf flag evaluates to false
            let result = matcher
                .evaluate_all_feature_flags(
                    flags.clone(),
                    None,
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap();
            assert!(!result.errors_while_computing_flags);
            assert_eq!(
                result.flags.get("leaf_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
            assert_eq!(
                result.flags.get("parent_flag").unwrap().to_value(),
                FlagValue::Boolean(false)
            );
        }
    }

    #[tokio::test]
    async fn test_get_matching_variant_with_cache() {
        let flag = create_test_flag_with_variants(1);
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let group_type_cache =
            mock_group_type_cache([("group_type_1".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("group_type_1".to_string(), json!("group_key_1"))]);

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );
        let variant = matcher
            .get_matching_variant(&flag, None, None, &None)
            .unwrap();
        assert!(variant.is_some(), "No variant was selected");
        assert!(
            ["control", "test", "test2"].contains(&variant.unwrap().as_str()),
            "Selected variant is not one of the expected options"
        );
    }

    #[tokio::test]
    async fn test_get_matching_variant_with_db() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = create_test_flag_with_variants(team.id);

        let group_type_cache = Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache,
            None,
        );

        let variant = matcher
            .get_matching_variant(&flag, None, None, &None)
            .unwrap();
        assert!(variant.is_some());
        assert!(["control", "test", "test2"].contains(&variant.unwrap().as_str()));
    }

    #[tokio::test]
    async fn test_is_condition_match_empty_properties() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(is_match);
        assert_eq!(reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_is_condition_match_flag_value_operator() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag, id: 2);

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                key: "1".to_string(),
                value: Some(json!(true)),
                operator: Some(OperatorType::FlagEvaluatesTo),
                prop_type: PropertyType::Flag,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher
            .flag_evaluation_state
            .add_flag_evaluation_result(1, FlagValue::Boolean(true));
        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(is_match);
        assert_eq!(reason, FeatureFlagMatchReason::ConditionMatch);
    }

    /// Verifies that interleaved filter types within a single condition (e.g., a Person
    /// property filter followed by a Flag filter) are evaluated correctly in Vec order.
    #[tokio::test]
    async fn test_is_condition_match_interleaved_filter_types() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        // Dependent flag id used in the flag-value filter
        let dependent_flag_id = 42;

        let flag = mock!(FeatureFlag);

        // Interleaved: Person filter, then Flag filter, then another Person filter.
        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![
                PropertyFilter {
                    key: "email".to_string(),
                    value: Some(json!("test@example.com")),
                    operator: Some(OperatorType::Exact),
                    prop_type: PropertyType::Person,
                    group_type_index: None,
                    negation: None,
                    compiled_regex: None,
                    extra: Default::default(),
                },
                PropertyFilter {
                    key: dependent_flag_id.to_string(),
                    value: Some(json!(true)),
                    operator: Some(OperatorType::FlagEvaluatesTo),
                    prop_type: PropertyType::Flag,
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
            ]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let mut person_properties = HashMap::new();
        person_properties.insert("email".to_string(), json!("test@example.com"));
        person_properties.insert("age".to_string(), json!(30));

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher
            .flag_evaluation_state
            .add_flag_evaluation_result(dependent_flag_id, FlagValue::Boolean(true));

        // All filters match: should pass
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&person_properties),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(is_match);
        assert_eq!(reason, FeatureFlagMatchReason::ConditionMatch);

        // Now make the person property filter (first in Vec) fail.
        // The loop should short-circuit on the first filter without evaluating the flag filter.
        let mut mismatched_properties = HashMap::new();
        mismatched_properties.insert("email".to_string(), json!("other@example.com"));
        mismatched_properties.insert("age".to_string(), json!(30));

        let mut matcher2 = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher2
            .flag_evaluation_state
            .add_flag_evaluation_result(dependent_flag_id, FlagValue::Boolean(true));

        let ctx2 = PropertyContext {
            person_properties: Some(&mismatched_properties),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher2
            .is_condition_match(&flag, &condition, &ctx2, None, &None)
            .unwrap();
        assert!(!is_match);
        assert_eq!(reason, FeatureFlagMatchReason::NoConditionMatch);

        // Make the flag-value filter (middle of Vec) fail while person filters match.
        let mut matcher3 = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher3
            .flag_evaluation_state
            .add_flag_evaluation_result(dependent_flag_id, FlagValue::Boolean(false));

        let ctx3 = PropertyContext {
            person_properties: Some(&person_properties),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher3
            .is_condition_match(&flag, &condition, &ctx3, None, &None)
            .unwrap();
        assert!(!is_match);
        assert_eq!(reason, FeatureFlagMatchReason::NoConditionMatch);
    }

    #[rstest::rstest]
    #[case::fetched_value_matches(Some(1), Some(1), Some(json!("pro")), OperatorType::Exact, true)]
    #[case::fetched_account_without_value_is_not_set(
        Some(1),
        Some(1),
        None,
        OperatorType::IsNotSet,
        true
    )]
    #[case::fetch_never_ran_fails_closed(Some(1), None, None, OperatorType::IsNotSet, false)]
    #[case::fetch_for_another_group_type_fails_closed(
        Some(1),
        Some(2),
        None,
        OperatorType::IsNotSet,
        false
    )]
    #[case::person_aggregation_fails_closed(None, Some(1), None, OperatorType::IsNotSet, false)]
    #[tokio::test]
    async fn test_is_condition_match_account_filter_trusts_only_a_fetched_account(
        #[case] aggregation: Option<i32>,
        #[case] fetched_index: Option<i32>,
        #[case] stored_value: Option<serde_json::Value>,
        #[case] operator: OperatorType,
        #[case] expected_match: bool,
    ) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);
        let definition_id = "0193c2a4-0000-7000-8000-000000000001";

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                key: definition_id.to_string(),
                value: Some(json!("pro")),
                operator: Some(operator),
                prop_type: PropertyType::AccountCustomProperty,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let account_values: HashMap<String, serde_json::Value> = stored_value
            .into_iter()
            .map(|value| (definition_id.to_string(), value))
            .collect();
        let mut account_properties = HashMap::new();
        if let Some(index) = fetched_index {
            matcher
                .flag_evaluation_state
                .set_account_properties(index, account_values.clone());
            account_properties.insert(index, account_values);
        }

        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &account_properties,
            aggregation,
            request_has_group_context: true,
        };
        let (is_match, _) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert_eq!(is_match, expected_match);
    }

    /// Regression test: when person-property DB prep never ran (`PersonPropertyState::Pending`,
    /// the matcher's default), a negative operator like `is_not` must not treat the missing
    /// key as a match. Fetch misses are transient, so failing open here would let a flag
    /// intermittently grant access to exactly the users a negative condition should exclude.
    #[tokio::test]
    async fn test_is_condition_match_is_not_fails_closed_when_person_properties_pending() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                key: "tenant".to_string(),
                value: Some(json!("mecklenburgische")),
                operator: Some(OperatorType::IsNot),
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        // Left at its default `Pending` state: DB prep never ran for this matcher.
        assert!(matcher.flag_evaluation_state.person_properties_pending());

        // Mirrors what `get_person_properties` returns for a Pending state with no
        // overrides: an empty map, since the fetch miss is swallowed into a default.
        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(!is_match, "a missing property must not satisfy is_not");
        assert_eq!(reason, FeatureFlagMatchReason::NoConditionMatch);
    }

    /// Regression test: when DB prep is deliberately skipped because request overrides
    /// cover every property the batch needs (`PersonPropertyState::Skipped`), a negative
    /// operator must still evaluate normally against the override-supplied value — the
    /// fail-closed handling for `Pending` must not make this legitimate path inconclusive.
    #[tokio::test]
    async fn test_is_condition_match_is_not_evaluates_normally_when_person_properties_skipped() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                key: "tenant".to_string(),
                value: Some(json!("mecklenburgische")),
                operator: Some(OperatorType::IsNot),
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher.flag_evaluation_state.skip_person_properties();
        assert!(!matcher.flag_evaluation_state.person_properties_pending());

        // Mirrors what `get_person_properties` returns for a Skipped state: the
        // override value is merged in and present under the filter's key.
        let mut overridden_person = HashMap::new();
        overridden_person.insert("tenant".to_string(), json!("acme"));
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&overridden_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(
            is_match,
            "acme is not mecklenburgische, so is_not should match"
        );
        assert_eq!(reason, FeatureFlagMatchReason::ConditionMatch);
    }

    /// Builds a matcher whose seeded group type mapping knows "organization" at index 0 —
    /// or, when `mapping_knows_organization` is false, a loaded but empty mapping, the
    /// stale-cache shape a request sees when the mapping was cached before the group type
    /// was added. Group-property DB prep is deliberately never run, so
    /// `group_properties_pending(0)` holds unless the caller marks the index fetched.
    async fn group_matcher_without_group_prep(
        organization_key: Option<serde_json::Value>,
        mapping_knows_organization: bool,
    ) -> (TestContext, FeatureFlagMatcher) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let organization_at_zero = HashMap::from([("organization".to_string(), 0)]);
        let groups = organization_key.map(|key| HashMap::from([("organization".to_string(), key)]));
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            mock_group_type_cache(organization_at_zero.clone()),
            groups,
        );
        // Set in production by `initialize_group_type_mappings_if_needed`, which a bare
        // `is_condition_match` test doesn't reach.
        let seeded_mapping = if mapping_knows_organization {
            organization_at_zero
        } else {
            HashMap::new()
        };
        matcher.set_group_type_mapping_for_test(GroupTypeMapping::new(seeded_mapping));
        (context, matcher)
    }

    fn organization_tier_filter(operator: OperatorType) -> PropertyFilter {
        PropertyFilter {
            key: "tier".to_string(),
            value: Some(json!("enterprise")),
            operator: Some(operator),
            prop_type: PropertyType::Group,
            group_type_index: Some(1),
            negation: None,
            compiled_regex: None,
            extra: Default::default(),
        }
    }

    /// A flag whose single condition aggregates on the person but filters on an organization
    /// property. This mixed shape is the one that reaches the group fetch state at all: a
    /// group-aggregated condition is skipped outright when no group key is present.
    fn mixed_targeting_flag(team_id: TeamId, operator: OperatorType) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![organization_tier_filter(operator)]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: Some(None),
                    extra: Default::default(),
                }],
                aggregation_group_type_index: None,
                ..Default::default()
            }
        )
    }

    /// Regression test: the group-property analogue of the person `Pending` guard. A
    /// negative operator must not read an unfetched group property map as "this group has
    /// no tier", which would grant the flag to precisely the enterprise organizations the
    /// condition excludes. The other cases pin the deliberate limits of that guard: the
    /// no-group-key exception applies only after the mapping resolves the filter's index,
    /// so a stale mapping that predates the group type must not read as "no group key".
    #[rstest::rstest]
    #[case::pending_fails_closed(
        true,
        true,
        false,
        false,
        "an unfetched group property must not satisfy is_not"
    )]
    #[case::fetched_empty_matches(
        true,
        true,
        true,
        true,
        "a fetched and genuinely empty group has no tier, so is_not should match"
    )]
    #[case::no_group_key_matches(
        false,
        true,
        false,
        true,
        "no group context should keep pre-existing behavior rather than fail closed"
    )]
    #[case::stale_mapping_fails_closed(
        true,
        false,
        false,
        false,
        "a loaded mapping that lacks the filter's index says nothing about the group, so is_not must not match"
    )]
    #[case::no_group_key_stale_mapping_matches(
        false,
        false,
        false,
        true,
        "a request with no group context gets the same answer under a stale mapping as under a loaded one"
    )]
    #[tokio::test]
    async fn test_is_condition_match_group_is_not_honors_group_property_fetch_state(
        #[case] with_group_key: bool,
        #[case] mapping_knows_organization: bool,
        #[case] mark_fetched: bool,
        #[case] expected_match: bool,
        #[case] scenario: &str,
    ) {
        let (_context, mut matcher) = group_matcher_without_group_prep(
            with_group_key.then(|| json!("acme")),
            mapping_knows_organization,
        )
        .await;
        let flag = mock!(FeatureFlag);
        if mark_fetched {
            matcher
                .flag_evaluation_state
                .mark_group_properties_fetched(0);
        }
        assert_eq!(
            matcher.flag_evaluation_state.group_properties_pending(0),
            !mark_fetched
        );

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                group_type_index: Some(0),
                ..organization_tier_filter(OperatorType::IsNot)
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        // Mirrors what the lazy loader caches for an index with no fetched properties.
        let group_properties = if with_group_key {
            HashMap::from([(0, HashMap::new())])
        } else {
            HashMap::new()
        };
        let ctx = PropertyContext {
            person_properties: None,
            group_properties: &group_properties,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: with_group_key,
        };
        let (is_match, _) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert_eq!(is_match, expected_match, "{scenario}");
    }

    /// Regression test: a real `GroupTypeCacheManager` failure must fail the flag, and its
    /// outcome must be reused for the rest of the request. Without the mapping
    /// the matcher cannot tell "the request sent no organization" from "the lookup broke", and
    /// the former reading would let `is_not` match an empty property map for an organization
    /// that is in fact excluded. The batch path also asks for the mapping once during setup
    /// and once during preparation, and failures are not cached, so without the recorded
    /// outcome an outage would cost every affected request two failed queries. A listed
    /// known-absent group key cannot open the guard either, because the failed mapping cannot
    /// resolve the filter's index to the group type name the request listed it under.
    #[rstest::rstest]
    #[case::nothing_listed(KnownAbsentProperties::default())]
    #[case::known_absent_tier_listed(known_absent_group("organization", &["tier"]))]
    #[tokio::test]
    async fn test_mixed_targeting_is_not_fails_closed_when_mapping_lookup_fails(
        #[case] known_absent: KnownAbsentProperties,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        context
            .create_group(
                team.id,
                "organization",
                "acme",
                json!({"tier": "enterprise"}),
            )
            .await
            .unwrap();
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"plan": "pro"})),
            )
            .await
            .unwrap();

        // A matching person filter alongside the group filter keeps the flag in DB
        // preparation, which succeeds. The flag can then fail only in evaluation, where the
        // failed lookup leaves the group filter unknown.
        let mut flag = mixed_targeting_flag(team.id, OperatorType::IsNot);
        flag.filters.groups[0]
            .properties
            .as_mut()
            .unwrap()
            .push(PropertyFilter {
                key: "plan".to_string(),
                value: Some(json!("pro")),
                operator: Some(OperatorType::Exact),
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            });

        let (group_type_cache, mapping_fetch_calls) = failing_group_type_cache();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            group_type_cache,
            Some(HashMap::from([("organization".to_string(), json!("acme"))])),
        )
        .with_known_absent_properties(known_absent);

        // A mapping failure is deliberately not propagated: it must not poison person flags in
        // the same batch, so evaluation proceeds and fails only the flags that read a group.
        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert_eq!(
            result.flags[&flag.key].reason.code, "database_unavailable",
            "a failed mapping lookup knows nothing about the organization, so the flag must fail"
        );
        assert_eq!(
            mapping_fetch_calls.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "the request must reuse its first failed mapping lookup rather than query again"
        );
        assert_eq!(
            db_prep_labels(&snapshotter),
            [["postgres", "evaluation", "error"]]
        );
    }

    /// Regression test: an organization the request names but that has no `posthog_group` row
    /// must still count as fetched. The fetch is authoritative for every requested pair, so
    /// "no row" means the organization genuinely has no tier and `is_not` should match. If the
    /// fetch path stopped recording that, the fail-closed guard would reject every such
    /// organization instead.
    #[tokio::test]
    async fn test_mixed_targeting_is_not_matches_group_with_no_stored_row() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let flag = mixed_targeting_flag(team.id, OperatorType::IsNot);
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            mock_group_type_cache(HashMap::from([("organization".to_string(), 1)])),
            Some(HashMap::from([(
                "organization".to_string(),
                json!("no-such-org"),
            )])),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        assert!(
            !matcher.flag_evaluation_state.group_properties_pending(1),
            "the fetch ran for the requested organization, so index 1 must not read as pending"
        );

        let match_result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(
            match_result.matches,
            "an organization with no stored properties has no tier, so is_not should match"
        );
    }

    /// Regression test: a group filter carrying its own `group_type_index` on a
    /// person-aggregated condition must have its properties loaded, so the organization's
    /// stored tier decides the flag. Before the fetch covered filter-level indexes, both
    /// operators resolved against an empty map, so `is` never matched and `is_not` always did.
    #[rstest::rstest]
    #[case::exact_matches_stored_tier(OperatorType::Exact, true)]
    #[case::is_not_rejects_stored_tier(OperatorType::IsNot, false)]
    #[tokio::test]
    async fn test_mixed_targeting_reads_stored_group_properties(
        #[case] operator: OperatorType,
        #[case] expected_match: bool,
    ) {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        context
            .create_group(
                team.id,
                "organization",
                "acme",
                json!({"tier": "enterprise"}),
            )
            .await
            .unwrap();

        let flag = mixed_targeting_flag(team.id, operator);
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            mock_group_type_cache(HashMap::from([("organization".to_string(), 1)])),
            Some(HashMap::from([("organization".to_string(), json!("acme"))])),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let match_result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert_eq!(
            match_result.matches, expected_match,
            "the organization's stored tier should decide the flag"
        );
    }

    /// Regression test: a group filter the fetch cannot serve must not pull its flag into
    /// DB preparation. With no usable organization key there is nothing to fetch for the
    /// filter and matching keeps the old no-group-key result either way, so selecting the
    /// flag anyway only cost an unnecessary person-property query.
    #[tokio::test]
    async fn test_mixed_targeting_without_group_key_skips_db_preparation() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let flag = mixed_targeting_flag(team.id, OperatorType::IsNot);
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            mock_group_type_cache(HashMap::from([("organization".to_string(), 1)])),
            None,
        );

        reset_fetch_calls_count();
        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        assert_eq!(
            result.flags.get(&flag.key).unwrap().to_value(),
            FlagValue::Boolean(true),
            "no group key keeps the pre-existing is_not behavior"
        );
        assert_eq!(
            get_fetch_calls_count(),
            0,
            "nothing is fetchable for this flag, so preparation must not run the person query"
        );
    }

    /// Regression test: a person property override must not stand in for a same-named group
    /// property. The request sends `tier` for the person while the condition filters on the
    /// organization's `tier`, and only the organization's stored value may decide the flag.
    /// When the override suppressed DB preparation, the organization's properties stayed
    /// unfetched and the fail-closed guard rejected the condition whichever way it pointed.
    #[tokio::test]
    async fn test_person_property_override_does_not_satisfy_same_named_group_filter() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        context
            .create_group(
                team.id,
                "organization",
                "acme",
                json!({"tier": "enterprise"}),
            )
            .await
            .unwrap();

        let flag = mixed_targeting_flag(team.id, OperatorType::Exact);
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            mock_group_type_cache(HashMap::from([("organization".to_string(), 1)])),
            Some(HashMap::from([("organization".to_string(), json!("acme"))])),
        );

        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                Some(HashMap::from([("tier".to_string(), json!("free"))])),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        assert_eq!(
            result.flags.get(&flag.key).unwrap().to_value(),
            FlagValue::Boolean(true),
            "the organization is enterprise, so the person's own tier must not decide the flag"
        );
    }

    /// Regression test: a group filter carrying its own `group_type_index` must be counted
    /// as a referenced group type even when no condition aggregates on it, otherwise its
    /// properties are never fetched and it always resolves against an empty map.
    #[test]
    fn test_referenced_group_type_indexes_includes_filter_level_index() {
        let flag = mock!(FeatureFlag,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![
                        mock!(PropertyFilter,
                            key: "tier".mock_into(),
                            value: Some(json!("enterprise")),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(3)
                        ),
                        mock!(PropertyFilter,
                            key: "plan".mock_into(),
                            value: Some(json!("pro")),
                            prop_type: PropertyType::Person
                        ),
                    ]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    // Person-aggregated: index 3 is referenced only by the filter.
                    aggregation_group_type_index: Some(None),
                    extra: Default::default(),
                }],
                ..Default::default()
            }
        );

        assert_eq!(
            FeatureFlagMatcher::referenced_group_type_indexes(&flag).collect::<HashSet<_>>(),
            HashSet::from([3])
        );
    }

    #[tokio::test]
    async fn test_v2_group_references_reach_the_group_readers() {
        use crate::flags::config_v2::Subject;
        use crate::flags::test_helpers::v2_filters_referencing;

        let flag = mock!(FeatureFlag,
            filters: v2_filters_referencing(&[Subject::Group(0)], Some(4))
        );
        assert_eq!(
            FeatureFlagMatcher::referenced_group_type_indexes(&flag).collect::<HashSet<_>>(),
            HashSet::from([0, 4])
        );

        let (_context, matcher) = group_matcher_without_group_prep(Some(json!("acme")), true).await;
        let industry = HashMap::from([("industry".to_string(), json!("tech"))]);
        let overrides = Some(HashMap::from([(
            "organization".to_string(),
            industry.clone(),
        )]));
        assert_eq!(
            matcher.merged_group_properties_for_flag(&flag, &overrides),
            HashMap::from([(0, industry)])
        );
    }

    /// Regression test: a `NOT_IN` cohort filter must not match when person-property DB prep
    /// never ran. Cohort evaluation reads the same property map as direct filters, so under
    /// `Pending` the person looks like they have no properties, the cohort resolves to "not a
    /// member", and `NOT_IN` flips that into a match — granting the flag to exactly the people
    /// the condition excludes. Cohorts are loaded here so the check can't pass by falling
    /// through the `cohorts: None` branch instead.
    #[tokio::test]
    async fn test_is_condition_match_cohort_not_in_fails_closed_when_person_properties_pending() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let condition = FlagPropertyGroup {
            variant: None,
            properties: Some(vec![PropertyFilter {
                key: "id".to_string(),
                value: Some(json!(42)),
                operator: Some(OperatorType::NotIn),
                prop_type: PropertyType::Cohort,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            ..Default::default()
        };

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher
            .flag_evaluation_state
            .set_cohorts(Arc::from(vec![Cohort {
                id: 42,
                team_id: 1,
                filters: Some(json!({
                    "properties": {
                        "type": "AND",
                        "values": [
                            {"key": "tenant", "type": "person", "value": "acme", "operator": "exact"}
                        ]
                    }
                })),
                ..Default::default()
            }]));
        // Left at its default `Pending` state: DB prep never ran for this matcher.
        assert!(matcher.flag_evaluation_state.person_properties_pending());

        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &condition, &ctx, None, &None)
            .unwrap();
        assert!(
            !is_match,
            "unknowable cohort membership must not satisfy NOT_IN"
        );
        assert_eq!(reason, FeatureFlagMatchReason::NoConditionMatch);
    }

    fn create_test_flag_with_variants(team_id: TeamId) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup, properties: None)],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: Some("Control".to_string()),
                            key: "control".to_string(),
                            rollout_percentage: 33.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test".to_string()),
                            key: "test".to_string(),
                            rollout_percentage: 33.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test2".to_string()),
                            key: "test2".to_string(),
                            rollout_percentage: 34.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: Some(1),
                ..Default::default()
            }
        )
    }

    #[tokio::test]
    async fn test_overrides_avoid_db_lookups() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("test@example.com"))
            ).mock_into()
        );

        let person_property_overrides =
            HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        reset_fetch_calls_count();
        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                Some(person_property_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let fetch_calls = get_fetch_calls_count();
        assert_eq!(
            fetch_calls,
            0,
            "Expected fetch_and_locally_cache_all_relevant_properties to be called exactly 0 times, but it was called {fetch_calls} times",
        );
        let legacy_response = LegacyFlagsResponse::from_response(result);
        assert!(!legacy_response.errors_while_computing_flags);
        assert_eq!(
            legacy_response.feature_flags.get("test_flag"),
            Some(&FlagValue::Boolean(true))
        );

        let cache = &matcher.flag_evaluation_state;
        assert!(cache.get_person_properties().is_none());
    }

    #[tokio::test]
    async fn test_concurrent_flag_evaluation() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let team_id = team.id;
        let flag = Arc::new(mock!(FeatureFlag, team_id: team.id));

        let mut handles = vec![];
        for i in 0..100 {
            let flag_clone = flag.clone();
            let router = context.create_postgres_router();
            let cohort_cache_clone = cohort_cache.clone();
            handles.push(tokio::spawn(async move {
                let matcher = FeatureFlagMatcher::new(
                    format!("test_user_{i}"),
                    None, // device_id
                    team_id,
                    router,
                    cohort_cache_clone,
                    empty_group_type_cache(),
                    None,
                );
                matcher
                    .get_match(&flag_clone, None, None, None, &None)
                    .unwrap()
            }));
        }

        let results: Vec<FeatureFlagMatch> = futures::future::join_all(handles)
            .await
            .into_iter()
            .map(|r| r.unwrap())
            .collect();

        // Check that all evaluations completed without errors
        assert_eq!(results.len(), 100);
    }

    #[tokio::test]
    async fn test_property_operators() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: vec![
                mock!(crate::properties::property_models::PropertyFilter,
                    key: "age".mock_into(),
                    value: Some(json!(25)),
                    operator: Some(OperatorType::Gte)
                ),
                mock!(crate::properties::property_models::PropertyFilter,
                    key: "email".mock_into(),
                    value: Some(json!("example@domain.com")),
                    operator: Some(OperatorType::Icontains)
                ),
            ].mock_into()
        );

        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"email": "user@example@domain.com", "age": 30})),
            )
            .await
            .unwrap();

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_empty_hashed_identifier() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let matcher = FeatureFlagMatcher::new(
            "".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // With empty distinct_id and 100% rollout, the flag should match
        // This is consistent with the Python implementation
        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_rollout_percentage() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let mut flag = mock!(FeatureFlag,
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup, rollout_percentage: Some(0.0))]
            )
        );

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(!result.matches);

        // Now set the rollout percentage to 100%
        flag.filters.groups[0].rollout_percentage = Some(100.0);

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_uneven_variant_distribution() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let mut flag = create_test_flag_with_variants(1);

        // Adjust variant rollout percentages to be uneven
        flag.filters.multivariate.as_mut().unwrap().variants = vec![
            MultivariateFlagVariant {
                name: Some("Control".to_string()),
                key: "control".to_string(),
                rollout_percentage: 10.0,
                ..Default::default()
            },
            MultivariateFlagVariant {
                name: Some("Test".to_string()),
                key: "test".to_string(),
                rollout_percentage: 30.0,
                ..Default::default()
            },
            MultivariateFlagVariant {
                name: Some("Test2".to_string()),
                key: "test2".to_string(),
                rollout_percentage: 60.0,
                ..Default::default()
            },
        ];

        // Ensure the flag is person-based by setting aggregation_group_type_index to None
        flag.filters.aggregation_group_type_index = None;

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let mut control_count = 0;
        let mut test_count = 0;
        let mut test2_count = 0;

        // Run the test multiple times to simulate distribution
        for i in 0..1000 {
            matcher.distinct_id = format!("user_{i}");
            let variant = matcher
                .get_matching_variant(&flag, None, None, &None)
                .unwrap();
            match variant.as_deref() {
                Some("control") => control_count += 1,
                Some("test") => test_count += 1,
                Some("test2") => test2_count += 1,
                _ => (),
            }
        }

        // Check that the distribution roughly matches the rollout percentages
        let total = control_count + test_count + test2_count;
        assert!((control_count as f64 / total as f64 - 0.10).abs() < 0.05);
        assert!((test_count as f64 / total as f64 - 0.30).abs() < 0.05);
        assert!((test2_count as f64 / total as f64 - 0.60).abs() < 0.05);
    }

    #[tokio::test]
    async fn test_missing_properties_in_db() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a person without properties
        context
            .insert_person(team.id, "test_user".to_string(), None)
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("test@example.com")),
                operator: None
            ).mock_into()
        );

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(!result.matches);
    }

    #[tokio::test]
    async fn test_malformed_property_data() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a person with malformed properties
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"age": "not_a_number"})),
            )
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: mock!(crate::properties::property_models::PropertyFilter,
                key: "age".mock_into(),
                value: Some(json!(25)),
                operator: Some(OperatorType::Gte)
            ).mock_into()
        );

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // The match should fail due to invalid data type
        assert!(!result.matches);
    }

    #[tokio::test]
    async fn test_evaluation_reasons() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let flag = mock!(FeatureFlag);

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            1,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let empty_person = HashMap::new();
        let empty_groups = HashMap::new();
        let ctx = PropertyContext {
            person_properties: Some(&empty_person),
            group_properties: &empty_groups,
            account_properties: &HashMap::new(),
            aggregation: None,
            request_has_group_context: false,
        };
        let (is_match, reason) = matcher
            .is_condition_match(&flag, &flag.filters.groups[0], &ctx, None, &None)
            .unwrap();

        assert!(is_match);
        assert_eq!(reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_complex_conditions() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            name: "Complex Flag".mock_into(),
            key: "complex_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("user1@example.com")),
                            operator: None,
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "age".to_string(),
                            value: Some(json!(30)),
                            operator: Some(OperatorType::Gte),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"email": "user2@example.com", "age": 35})),
            )
            .await
            .unwrap();

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_complex_cohort_conditions() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a cohort with complex conditions
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": "@posthog\\.com$",
                                    "negation": false,
                                    "operator": "regex"
                                }]
                            },
                            {
                                "type": "AND",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": ["fuziontech@gmail.com"],
                                    "operator": "exact"
                                }]
                            },
                            {
                                "type": "AND",
                                "values": [{
                                    "key": "distinct_id",
                                    "type": "person",
                                    "value": ["D_9eluZIT3gqjO9dJqo1aDeqTbAG4yLwXFhN0bz_Vfc"],
                                    "operator": "exact"
                                }]
                            },
                            {
                                "type": "OR",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": ["neil@posthog.com"],
                                    "negation": false,
                                    "operator": "exact"
                                }]
                            },
                            {
                                "type": "OR",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": ["corywatilo@gmail.com"],
                                    "negation": false,
                                    "operator": "exact"
                                }]
                            },
                            {
                                "type": "OR",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": "@leads\\.io$",
                                    "negation": false,
                                    "operator": "regex"
                                }]
                            },
                            {
                                "type": "OR",
                                "values": [{
                                    "key": "email",
                                    "type": "person",
                                    "value": "@desertcart\\.io$",
                                    "negation": false,
                                    "operator": "regex"
                                }]
                            }
                        ]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Test case 1: Should match - posthog.com email (AND condition)
        context
            .insert_person(
                team.id,
                "test_user_1".to_string(),
                Some(json!({
                    "email": "test@posthog.com",
                    "distinct_id": "test_user_1"
                })),
            )
            .await
            .unwrap();

        // Test case 2: Should match - fuziontech@gmail.com (AND condition)
        context
            .insert_person(
                team.id,
                "test_user_2".to_string(),
                Some(json!({
                    "email": "fuziontech@gmail.com",
                    "distinct_id": "test_user_2"
                })),
            )
            .await
            .unwrap();

        // Test case 3: Should match - specific distinct_id (AND condition)
        context
            .insert_person(
                team.id,
                "D_9eluZIT3gqjO9dJqo1aDeqTbAG4yLwXFhN0bz_Vfc".to_string(),
                Some(json!({
                    "email": "other@example.com",
                    "distinct_id": "D_9eluZIT3gqjO9dJqo1aDeqTbAG4yLwXFhN0bz_Vfc"
                })),
            )
            .await
            .unwrap();

        // Test case 4: Should match - neil@posthog.com (OR condition)
        context
            .insert_person(
                team.id,
                "test_user_4".to_string(),
                Some(json!({
                    "email": "neil@posthog.com",
                    "distinct_id": "test_user_4"
                })),
            )
            .await
            .unwrap();

        // Test case 5: Should match - @leads.io email (OR condition with regex)
        context
            .insert_person(
                team.id,
                "test_user_5".to_string(),
                Some(json!({
                    "email": "test@leads.io",
                    "distinct_id": "test_user_5"
                })),
            )
            .await
            .unwrap();

        // Test case 6: Should NOT match - random email
        context
            .insert_person(
                team.id,
                "test_user_6".to_string(),
                Some(json!({
                    "email": "random@example.com",
                    "distinct_id": "test_user_6"
                })),
            )
            .await
            .unwrap();

        // Create a feature flag using this cohort and verify matches
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Test each case
        for (user_id, should_match) in [
            ("test_user_1", true),                                 // @posthog.com
            ("test_user_2", true),                                 // fuziontech@gmail.com
            ("D_9eluZIT3gqjO9dJqo1aDeqTbAG4yLwXFhN0bz_Vfc", true), // specific distinct_id
            ("test_user_4", true),                                 // neil@posthog.com
            ("test_user_5", true),                                 // @leads.io
            ("test_user_6", false),                                // random@example.com
        ] {
            let router = context.create_postgres_router();
            let mut matcher = FeatureFlagMatcher::new(
                user_id.to_string(),
                None, // device_id
                team.id,
                router,
                cohort_cache.clone(),
                empty_group_type_cache(),
                None,
            );

            matcher
                .prepare_flag_evaluation_state(&[&flag])
                .await
                .unwrap();

            let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
            assert_eq!(
                result.matches,
                should_match,
                "User {} should{} match",
                user_id,
                if should_match { "" } else { " not" }
            );
        }
    }

    #[tokio::test]
    async fn test_basic_cohort_matching() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a cohort with the condition that matches the test user's properties
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "125",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a person with properties that match the cohort condition
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 126})),
            )
            .await
            .unwrap();

        // Define a flag with a cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_not_in_cohort_matching() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a cohort with a condition that does not match the test user's properties
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "130",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a person with properties that do not match the cohort condition
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 126})),
            )
            .await
            .unwrap();

        // Define a flag with a NotIn cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::NotIn),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_not_in_cohort_matching_user_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a cohort with a condition that matches the test user's properties
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "125",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a person with properties that match the cohort condition
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 126})),
            )
            .await
            .unwrap();

        // Define a flag with a NotIn cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::NotIn),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // The user matches the cohort, but the flag is set to NotIn, so it should evaluate to false
        assert!(!result.matches);
    }

    #[tokio::test]
    async fn test_cohort_dependent_on_another_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a base cohort
        let base_cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "125",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a dependent cohort that includes the base cohort
        let dependent_cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "id",
                                "type": "cohort",
                                "value": base_cohort_row.id,
                                "negation": false,
                                "operator": "in"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a person with properties that match the base cohort condition
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 126})),
            )
            .await
            .unwrap();

        // Define a flag with a cohort filter that depends on another cohort
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(dependent_cohort_row.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(result.matches);
    }

    #[tokio::test]
    async fn test_in_cohort_matching_user_not_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a cohort with a condition that does not match the test user's properties
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "130",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        // Insert a person with properties that do not match the cohort condition
        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 125})),
            )
            .await
            .unwrap();

        // Define a flag with an In cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_row.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // The user does not match the cohort, and the flag is set to In, so it should evaluate to false
        assert!(!result.matches);
    }

    #[tokio::test]
    async fn test_static_cohort_matching_user_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a static cohort
        let cohort = context
            .insert_cohort(
                team.id,
                Some("Static Cohort".to_string()),
                json!({}), // Static cohorts don't have property filters
                true,      // is_static = true
            )
            .await
            .unwrap();

        // Insert a person
        let distinct_id = "static_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "static@user.com"})),
            )
            .await
            .unwrap();

        // Retrieve the person's ID
        let person_id = context
            .get_person_id_by_distinct_id(team.id, &distinct_id)
            .await
            .unwrap();

        // Associate the person with the static cohort
        context
            .add_person_to_cohort(cohort.id, person_id)
            .await
            .unwrap();

        // Define a flag with an 'In' cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "User should match the static cohort and flag"
        );
    }

    #[tokio::test]
    async fn test_detailed_analysis_resolves_static_cohort_filters_against_cohort_membership() {
        // A static member's membership reaches condition analysis only through the cache that
        // `prepare_flag_evaluation_state` seeds, because the dynamic path scores every static
        // cohort as a non-match. Without that seed the condition shows MATCHED above a line
        // saying the person is not in the cohort.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort = context
            .insert_cohort(team.id, Some("Static Cohort".to_string()), json!({}), true)
            .await
            .unwrap();

        let distinct_id = "static_analysis_user".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({})))
            .await
            .unwrap();
        let person_id = context
            .get_person_id_by_distinct_id(team.id, &distinct_id)
            .await
            .unwrap();
        context
            .add_person_to_cohort(cohort.id, person_id)
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            distinct_id,
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .with_detailed_analysis(true);

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(flags, None, None, None, Uuid::new_v4(), None, false)
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        let flag_details = result.flags.get("test_flag").unwrap();
        assert_eq!(flag_details.to_value(), FlagValue::Boolean(true));

        let conditions = flag_details
            .conditions
            .as_ref()
            .expect("detailed_analysis(true) should populate conditions");
        assert_eq!(conditions.len(), 1);
        assert!(conditions[0].matched);
        assert_eq!(
            conditions[0].properties[0].explanation,
            format!("Person is in cohort {}", cohort.id)
        );
        assert!(conditions[0].properties[0].matched);
    }

    fn flag_with_group(
        team_id: TeamId,
        group: FlagPropertyGroup,
        multivariate: MultivariateFlagOptions,
    ) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            key: "freeze-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![group],
                multivariate: Some(multivariate),
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        )
    }

    async fn evaluate_flag(
        context: &TestContext,
        team_id: TeamId,
        cohort_cache: &Arc<CohortCacheManager>,
        distinct_id: &str,
        flag: &FeatureFlag,
    ) -> FeatureFlagMatch {
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.to_string(),
            None,
            team_id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher
            .prepare_flag_evaluation_state(&[flag])
            .await
            .unwrap();
        matcher.get_match(flag, None, None, None, &None).unwrap()
    }

    #[tokio::test]
    async fn test_frozen_exposure_flag_keeps_enrolled_variant_and_excludes_new_user() {
        // Correctness proof for the experiments "freeze exposure" action against the real matcher.
        // Freezing AND-s a static-cohort condition into every existing multivariate release group
        // (products/experiments/backend/experiment_service.py::_transform_filters_for_frozen_exposure).
        // The user-facing guarantee: an already-exposed user (in the snapshot cohort) keeps matching
        // AND keeps the exact same variant, while a brand-new user (not in the cohort) no longer matches.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort = context
            .insert_cohort(
                team.id,
                Some("Exposure snapshot".to_string()),
                json!({}),
                true,
            )
            .await
            .unwrap();

        // The enrolled user is in the snapshot cohort; the new user is not.
        let enrolled_id = "enrolled_user".to_string();
        let new_id = "new_user".to_string();
        for distinct_id in [&enrolled_id, &new_id] {
            context
                .insert_person(team.id, distinct_id.clone(), None)
                .await
                .unwrap();
        }
        let enrolled_person_id = context
            .get_person_id_by_distinct_id(team.id, &enrolled_id)
            .await
            .unwrap();
        context
            .add_person_to_cohort(cohort.id, enrolled_person_id)
            .await
            .unwrap();

        // Both flags share this 50/50 split; freezing must not perturb it.
        let multivariate = MultivariateFlagOptions {
            variants: vec![
                MultivariateFlagVariant {
                    name: Some("Control".to_string()),
                    key: "control".to_string(),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    name: Some("Test".to_string()),
                    key: "test".to_string(),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };

        // Open flag: one catch-all group at 100%, everyone matches.
        let open_group = FlagPropertyGroup {
            properties: Some(vec![]),
            rollout_percentage: Some(100.0),
            variant: None,
            ..Default::default()
        };

        // Frozen flag: the freeze transform appends the snapshot-cohort condition to that same group
        // (mirroring _transform_filters_for_frozen_exposure) and leaves everything else untouched.
        let mut frozen_group = open_group.clone();
        frozen_group
            .properties
            .get_or_insert_with(Vec::new)
            .push(PropertyFilter {
                key: "id".to_string(),
                value: Some(json!(cohort.id)),
                operator: Some(OperatorType::In),
                prop_type: PropertyType::Cohort,
                group_type_index: None,
                negation: Some(false),
                compiled_regex: None,
                extra: Default::default(),
            });

        let open_flag = flag_with_group(team.id, open_group, multivariate.clone());
        let frozen_flag = flag_with_group(team.id, frozen_group, multivariate);

        // Variants each user receives while the flag is still open to everyone.
        let enrolled_open =
            evaluate_flag(&context, team.id, &cohort_cache, &enrolled_id, &open_flag).await;
        let new_open = evaluate_flag(&context, team.id, &cohort_cache, &new_id, &open_flag).await;
        assert!(enrolled_open.matches && enrolled_open.variant.is_some());
        assert!(new_open.matches);

        // After freezing: the enrolled user still matches and keeps the exact same variant...
        let enrolled_frozen =
            evaluate_flag(&context, team.id, &cohort_cache, &enrolled_id, &frozen_flag).await;
        assert!(enrolled_frozen.matches, "enrolled user should still match");
        assert_eq!(
            enrolled_frozen.variant, enrolled_open.variant,
            "enrolled user's variant must be unchanged by freezing"
        );

        // ...and the brand-new user no longer matches — enrollment is frozen.
        let new_frozen =
            evaluate_flag(&context, team.id, &cohort_cache, &new_id, &frozen_flag).await;
        assert!(
            !new_frozen.matches,
            "new user should be excluded after freeze"
        );
    }

    #[tokio::test]
    async fn test_static_cohort_matching_user_not_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a static cohort
        let cohort = context
            .insert_cohort(
                team.id,
                Some("Another Static Cohort".to_string()),
                json!({}), // Static cohorts don't have property filters
                true,
            )
            .await
            .unwrap();

        // Insert a person
        let distinct_id = "non_static_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "nonstatic@user.com"})),
            )
            .await
            .unwrap();

        // Note: Do NOT associate the person with the static cohort

        // Define a flag with an 'In' cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            !result.matches,
            "User should not match the static cohort and flag"
        );
    }

    #[tokio::test]
    async fn test_static_cohort_not_in_matching_user_not_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a static cohort
        let cohort = context
            .insert_cohort(
                team.id,
                Some("Static Cohort NotIn".to_string()),
                json!({}), // Static cohorts don't have property filters
                true,      // is_static = true
            )
            .await
            .unwrap();

        // Insert a person
        let distinct_id = "not_in_static_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "notinstatic@user.com"})),
            )
            .await
            .unwrap();

        // No association with the static cohort

        // Define a flag with a 'NotIn' cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::NotIn),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "User not in the static cohort should match the 'NotIn' flag"
        );
    }

    #[tokio::test]
    async fn test_static_cohort_not_in_matching_user_in_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a static cohort
        let cohort = context
            .insert_cohort(
                team.id,
                Some("Static Cohort NotIn User In".to_string()),
                json!({}), // Static cohorts don't have property filters
                true,      // is_static = true
            )
            .await
            .unwrap();

        // Insert a person
        let distinct_id = "in_not_in_static_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "innotinstatic@user.com"})),
            )
            .await
            .unwrap();

        // Retrieve the person's ID
        let person_id = context
            .get_person_id_by_distinct_id(team.id, &distinct_id)
            .await
            .unwrap();

        // Associate the person with the static cohort
        context
            .add_person_to_cohort(cohort.id, person_id)
            .await
            .unwrap();

        // Define a flag with a 'NotIn' cohort filter
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::NotIn),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            !result.matches,
            "User in the static cohort should not match the 'NotIn' flag"
        );
    }

    /// Membership provider that returns a fixed membership map and counts calls,
    /// standing in for the behavioral cohorts DB in realtime cohort tests.
    struct FixedMembershipProvider {
        memberships: HashMap<CohortId, bool>,
        calls: AtomicU32,
    }

    impl FixedMembershipProvider {
        fn new(memberships: HashMap<CohortId, bool>) -> Self {
            Self {
                memberships,
                calls: AtomicU32::new(0),
            }
        }
    }

    #[async_trait]
    impl CohortMembershipProvider for FixedMembershipProvider {
        async fn check_memberships(
            &self,
            _team_id: TeamId,
            _person_uuid: Uuid,
            cohort_ids: &[CohortId],
        ) -> Result<HashMap<CohortId, bool>, CohortMembershipError> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Ok(cohort_ids
                .iter()
                .map(|id| (*id, self.memberships.get(id).copied().unwrap_or(false)))
                .collect())
        }
    }

    /// Membership provider that always fails, simulating an unavailable
    /// behavioral cohorts database.
    struct FailingMembershipProvider;

    #[async_trait]
    impl CohortMembershipProvider for FailingMembershipProvider {
        async fn check_memberships(
            &self,
            _team_id: TeamId,
            _person_uuid: Uuid,
            _cohort_ids: &[CohortId],
        ) -> Result<HashMap<CohortId, bool>, CohortMembershipError> {
            Err(CohortMembershipError::QueryFailed(
                "behavioral cohorts DB unavailable".to_string(),
            ))
        }
    }

    /// `condition_type` flags for a cohort with a behavioral condition — required for
    /// `Cohort::uses_realtime_membership()` to route through the `cohort_membership`
    /// provider rather than falling back to dynamic filter evaluation.
    fn behavioral_condition_type() -> serde_json::Value {
        json!({
            "person_properties": false, "behavioral": true, "lifecycle": false, "cohorts": false
        })
    }

    /// Cohort filters requiring person property plan == `plan`, used so tests can
    /// tell provider-driven results apart from dynamic filter evaluation.
    fn plan_cohort_filters(plan: &str) -> serde_json::Value {
        json!({
            "properties": {
                "type": "OR",
                "values": [{
                    "type": "AND",
                    "values": [{
                        "key": "plan",
                        "type": "person",
                        "value": [plan],
                        "operator": "exact",
                        "negation": false
                    }]
                }]
            }
        })
    }

    fn flag_targeting_cohort(team_id: TeamId, cohort_id: CohortId) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort_id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        )
    }

    #[tokio::test]
    async fn test_realtime_cohort_membership_from_provider_matches_flag() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Realtime cohort with a backfill timestamp and a behavioral condition_type, so
        // membership comes from the provider (uses_realtime_membership() requires all
        // three). Its filters require plan=enterprise, which the person does NOT
        // satisfy — a match can only come from the provider. The filters themselves are
        // person-property (not actually behavioral) purely so this test can tell a
        // provider-driven result apart from dynamic filter evaluation; condition_type is
        // set directly since this test is exercising the matcher's provider routing, not
        // condition_type derivation (covered separately in cohort_models.rs tests).
        let cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Realtime Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
                Some(behavioral_condition_type()),
                None,
            )
            .await
            .unwrap();

        let distinct_id = "realtime_member_user".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": "free"})))
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        let provider = Arc::new(FixedMembershipProvider::new(HashMap::from([(
            cohort.id, true,
        )])));
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(provider.clone())
        .with_realtime_cohort_evaluation(true);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "Provider-reported membership should match the flag even though dynamic filter evaluation would not"
        );
        assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn test_realtime_cohort_membership_from_provider_matches_flag_on_including_cohort() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let realtime_cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Realtime Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
                Some(behavioral_condition_type()),
                None,
            )
            .await
            .unwrap();
        let wrapper_cohort = context
            .insert_cohort(
                team.id,
                Some("Wrapper Cohort".to_string()),
                json!({
                    "properties": {
                        "type": "AND",
                        "values": [{
                            "type": "AND",
                            "values": [
                                {"key": "plan", "type": "person", "value": ["free"], "operator": "exact"},
                                {"key": "id", "type": "cohort", "value": realtime_cohort.id}
                            ]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        let distinct_id = "realtime_nested_member_user".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": "free"})))
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, wrapper_cohort.id);

        let provider = Arc::new(FixedMembershipProvider::new(HashMap::from([(
            realtime_cohort.id,
            true,
        )])));
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(provider.clone())
        .with_realtime_cohort_evaluation(true);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "The wrapper should read the provider's membership for the realtime cohort it includes"
        );
        assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn test_realtime_cohort_provider_error_degrades_to_non_member() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // The person DOES satisfy the cohort's filters (plan=enterprise), so if a
        // provider failure wrongly fell through to dynamic evaluation the flag
        // would match. Graceful degradation must treat the person as a non-member.
        // condition_type is set directly (see comment in the sibling test above) so this
        // cohort qualifies for uses_realtime_membership() and routes through the provider.
        let cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Realtime Cohort Degraded".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
                Some(behavioral_condition_type()),
                None,
            )
            .await
            .unwrap();

        let distinct_id = "realtime_degraded_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"plan": "enterprise"})),
            )
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(Arc::new(FailingMembershipProvider))
        .with_realtime_cohort_evaluation(true);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .expect("provider failure must not fail flag evaluation");

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            !result.matches,
            "On provider failure the person must be treated as a non-member, not re-evaluated dynamically"
        );
    }

    #[tokio::test]
    async fn test_realtime_cohort_gate_off_skips_provider_and_falls_back_to_dynamic() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort = context
            .insert_cohort_with_type(
                team.id,
                Some("Realtime Cohort Gated".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
            )
            .await
            .unwrap();

        let distinct_id = "realtime_gated_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"plan": "enterprise"})),
            )
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        // The provider would report non-membership; with the rollout gate off it
        // must never be consulted and the cohort evaluates dynamically instead.
        let provider = Arc::new(FixedMembershipProvider::new(HashMap::from([(
            cohort.id, false,
        )])));
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(provider.clone())
        .with_realtime_cohort_evaluation(false);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "With the gate off the cohort should fall back to dynamic filter evaluation"
        );
        assert_eq!(
            provider.calls.load(Ordering::SeqCst),
            0,
            "Provider must not be consulted when realtime cohort evaluation is disabled"
        );
    }

    // A behavioral-cohort non-match must report NoConditionMatchCohortNotEvaluated, not a bare
    // NoConditionMatch: the evaluator can't resolve behavioral membership, so the negative is unreliable.
    // An operator the matcher does not honor rejects the person whatever the membership is, so that
    // negative is reliable and keeps the bare reason.
    #[rstest::rstest]
    #[case::supported_operator(None, FeatureFlagMatchReason::NoConditionMatchCohortNotEvaluated)]
    #[case::unsupported_operator(
        Some(OperatorType::Exact),
        FeatureFlagMatchReason::NoConditionMatch
    )]
    #[tokio::test]
    async fn test_behavioral_cohort_non_match_reason_follows_the_cohort_operator(
        #[case] operator_override: Option<OperatorType>,
        #[case] expected_reason: FeatureFlagMatchReason,
    ) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Behavioral Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
                Some(behavioral_condition_type()),
                None,
            )
            .await
            .unwrap();

        let distinct_id = "behavioral_non_member".to_string();
        // Person does NOT satisfy the cohort filters, so dynamic evaluation is a non-match.
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": "free"})))
            .await
            .unwrap();

        let mut flag = flag_targeting_cohort(team.id, cohort.id);
        if let Some(operator) = operator_override {
            flag.filters.groups[0].properties.as_mut().unwrap()[0].operator = Some(operator);
        }

        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_realtime_cohort_evaluation(false);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(!result.matches);
        assert_eq!(result.reason, expected_reason);
        // Serializes as the backward-compatible code; the enriched signal rides the description.
        assert_eq!(result.reason.to_string(), "no_condition_match");
    }

    #[tokio::test]
    async fn test_person_property_cohort_non_match_keeps_plain_no_condition_match_reason() {
        // A cohort without a behavioral condition is fully evaluable from person properties,
        // so a genuine non-match must stay NoConditionMatch and not be over-labeled.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let cohort = context
            .insert_cohort(
                team.id,
                Some("Person Property Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
            )
            .await
            .unwrap();

        let distinct_id = "person_property_non_member".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": "free"})))
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(!result.matches);
        assert_eq!(result.reason, FeatureFlagMatchReason::NoConditionMatch);
    }

    #[derive(Debug, Clone, Copy)]
    enum NullIsSetTarget {
        PersonFilter,
        DetailedAnalysis,
        PersonPropertyCohort,
        V2Predicate,
    }

    #[rstest::rstest]
    #[case::person_filter_on(NullIsSetTarget::PersonFilter, true, false)]
    #[case::person_filter_off(NullIsSetTarget::PersonFilter, false, true)]
    #[case::detailed_analysis_on(NullIsSetTarget::DetailedAnalysis, true, false)]
    #[case::detailed_analysis_off(NullIsSetTarget::DetailedAnalysis, false, true)]
    #[case::cohort_on(NullIsSetTarget::PersonPropertyCohort, true, false)]
    #[case::cohort_off(NullIsSetTarget::PersonPropertyCohort, false, true)]
    #[case::v2_on(NullIsSetTarget::V2Predicate, true, false)]
    #[case::v2_off(NullIsSetTarget::V2Predicate, false, true)]
    #[tokio::test]
    async fn test_is_set_on_null_person_property_follows_null_counts_as_not_set(
        #[case] target: NullIsSetTarget,
        #[case] null_counts_as_not_set: bool,
        #[case] expected_enabled: bool,
    ) {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = Uuid::new_v4().to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": null})))
            .await
            .unwrap();

        let is_set_on_plan =
            json!([{"key": "plan", "type": "person", "operator": "is_set", "value": "is_set"}]);
        let flag = match target {
            NullIsSetTarget::PersonFilter | NullIsSetTarget::DetailedAnalysis => {
                person_property_flag(1, team.id, "null_is_set", "plan", OperatorType::IsSet)
            }
            NullIsSetTarget::PersonPropertyCohort => {
                let cohort = context
                    .insert_cohort(
                        team.id,
                        Some("Plan is set".to_string()),
                        json!({
                            "properties": {
                                "type": "OR",
                                "values": [{"type": "AND", "values": is_set_on_plan}]
                            }
                        }),
                        false,
                    )
                    .await
                    .unwrap();
                flag_targeting_cohort(team.id, cohort.id)
            }
            NullIsSetTarget::V2Predicate => v2_person_flag(team.id, "null_is_set", is_set_on_plan),
        };

        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let detailed_analysis = matches!(target, NullIsSetTarget::DetailedAnalysis);
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id,
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_null_counts_as_not_set(null_counts_as_not_set)
        .with_detailed_analysis(detailed_analysis);

        let response = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let details = &response.flags[&flag.key];
        assert!(!details.failed, "{target:?} must evaluate, not fail");
        assert_eq!(details.enabled, expected_enabled, "{target:?}");
        if detailed_analysis {
            let conditions = details.conditions.as_ref().expect("analysis conditions");
            let plan = conditions[0]
                .properties
                .iter()
                .find(|p| p.key == "plan")
                .unwrap();
            assert_eq!(plan.matched, expected_enabled);
        }
    }

    #[tokio::test]
    async fn test_disambiguated_policy_person_stamp_only_falls_back_to_dynamic() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // The person satisfies the filters and the provider reports non-membership, so a
        // match can only have come from dynamic evaluation.
        let cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Person Stamp Only Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                Some(Utc::now()),
                None,
                Some(behavioral_condition_type()),
                None,
            )
            .await
            .unwrap();

        let distinct_id = "person_stamp_only_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"plan": "enterprise"})),
            )
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        let provider = Arc::new(FixedMembershipProvider::new(HashMap::from([(
            cohort.id, false,
        )])));
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(provider.clone())
        .with_realtime_cohort_evaluation(true)
        .with_membership_stamp_policy(MembershipStampPolicy::EventsOrCalculationStamp);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "A person-stamp-only cohort must evaluate dynamically under the disambiguated policy"
        );
        assert_eq!(
            provider.calls.load(Ordering::SeqCst),
            0,
            "Provider must not be consulted for a cohort only the overloaded person stamp vouches for"
        );
    }

    #[tokio::test]
    async fn test_disambiguated_policy_calculation_stamp_consults_provider() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // The person's plan is free, so dynamic evaluation cannot match and a match proves
        // both the provider was consulted and the stamp round-tripped through PG.
        let cohort = context
            .insert_cohort_with_type_and_condition_type(
                team.id,
                Some("Calc Stamp Cohort".to_string()),
                plan_cohort_filters("enterprise"),
                false,
                Some(CohortType::Realtime),
                None,
                None,
                Some(behavioral_condition_type()),
                Some(Utc::now()),
            )
            .await
            .unwrap();

        let distinct_id = "calc_stamp_user".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), Some(json!({"plan": "free"})))
            .await
            .unwrap();

        let flag = flag_targeting_cohort(team.id, cohort.id);

        let provider = Arc::new(FixedMembershipProvider::new(HashMap::from([(
            cohort.id, true,
        )])));
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        )
        .with_cohort_membership_provider(provider.clone())
        .with_realtime_cohort_evaluation(true)
        .with_membership_stamp_policy(MembershipStampPolicy::EventsOrCalculationStamp);

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "A calculation-stamped cohort must route through the provider under the disambiguated policy"
        );
        assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn test_evaluate_feature_flags_with_experience_continuity() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "user3".to_string();

        // Insert person
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "user3@example.com"})),
            )
            .await
            .unwrap();

        let group_type_cache = Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        // Create flag with experience continuity
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_continuity".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("user3@example.com")),
                        operator: None,
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        // Set hash key override
        let router = context.create_postgres_router();
        set_feature_flag_hash_key_overrides(
            &router,
            team.id,
            vec![distinct_id.clone()],
            "hash_key_continuity".to_string(),
        )
        .await
        .unwrap();

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("hash_key_continuity".to_string()),
            Uuid::new_v4(),
            None,
            false,
        )
        .await
        .unwrap();

        let legacy_response = LegacyFlagsResponse::from_response(result);
        assert!(
            !legacy_response.errors_while_computing_flags,
            "No error should occur"
        );
        assert_eq!(
            legacy_response.feature_flags.get("flag_continuity"),
            Some(&FlagValue::Boolean(true)),
            "Flag should be evaluated as true with continuity"
        );
    }

    #[tokio::test]
    async fn test_evaluate_feature_flags_with_continuity_missing_override() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "user4".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "user4@example.com"})),
            )
            .await
            .unwrap();

        let group_type_cache = Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        // Create flag with experience continuity
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_continuity_missing".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("user4@example.com")),
                        operator: None,
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            None,
        )
        .evaluate_all_feature_flags(flags, None, None, None, Uuid::new_v4(), None, false)
        .await
        .unwrap();

        assert!(result.flags.get("flag_continuity_missing").unwrap().enabled);

        let legacy_response = LegacyFlagsResponse::from_response(result);
        assert!(
            !legacy_response.errors_while_computing_flags,
            "No error should occur"
        );
        assert_eq!(
            legacy_response.feature_flags.get("flag_continuity_missing"),
            Some(&FlagValue::Boolean(true)),
            "Flag should be evaluated as true even without continuity override"
        );
    }

    #[tokio::test]
    async fn test_evaluate_all_feature_flags_mixed_continuity() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "user5".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "user5@example.com"})),
            )
            .await
            .unwrap();

        let group_type_cache = Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        // Create flag with continuity
        let flag_continuity = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_continuity_mix".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("user5@example.com")),
                        operator: None,
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        // Create flag without continuity
        let flag_no_continuity = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_no_continuity_mix".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "age".to_string(),
                        value: Some(json!(30)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Set hash key override for the continuity flag
        let router2 = context.create_postgres_router();
        set_feature_flag_hash_key_overrides(
            &router2,
            team.id,
            vec![distinct_id.clone()],
            "hash_key_mixed".to_string(),
        )
        .await
        .unwrap();

        let flags =
            flag_list_with_metadata(vec![flag_continuity.clone(), flag_no_continuity.clone()]);

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            Some(HashMap::from([("age".to_string(), json!(35))])),
            None,
            Some("hash_key_mixed".to_string()),
            Uuid::new_v4(),
            None,
            false,
        )
        .await
        .unwrap();

        let legacy_response = LegacyFlagsResponse::from_response(result);
        assert!(
            !legacy_response.errors_while_computing_flags,
            "No error should occur"
        );
        assert_eq!(
            legacy_response.feature_flags.get("flag_continuity_mix"),
            Some(&FlagValue::Boolean(true)),
            "Continuity flag should be evaluated as true"
        );
        assert_eq!(
            legacy_response.feature_flags.get("flag_no_continuity_mix"),
            Some(&FlagValue::Boolean(true)),
            "Non-continuity flag should be evaluated based on properties"
        );
    }

    #[tokio::test]
    async fn test_variant_override_in_condition() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "test_user".to_string();

        // Insert a person with properties that will match our condition
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "test@example.com"})),
            )
            .await
            .unwrap();

        // Create a flag with multiple variants and a condition with a variant override
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "test_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("test@example.com")),
                        operator: None,
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: Some("control".to_string()), // Override to always show "control" variant
                    ..Default::default()
                }],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: Some("Control".to_string()),
                            key: "control".to_string(),
                            rollout_percentage: 25.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test".to_string()),
                            key: "test".to_string(),
                            rollout_percentage: 25.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test2".to_string()),
                            key: "test2".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // The condition matches and has a variant override, so it should return "control"
        // regardless of what the hash-based variant computation would return
        assert!(result.matches);
        assert_eq!(result.variant, Some("control".to_string()));

        // Now test with an invalid variant override
        let flag_invalid_override = mock!(FeatureFlag,
            team_id: team.id,
            key: "test_flag_invalid".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("test@example.com")),
                        operator: None,
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: Some("nonexistent_variant".to_string()), // Override with invalid variant
                    ..Default::default()
                }],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: Some("Control".to_string()),
                            key: "control".to_string(),
                            rollout_percentage: 25.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test".to_string()),
                            key: "test".to_string(),
                            rollout_percentage: 75.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag_invalid_override])
            .await
            .unwrap();

        let result_invalid = matcher
            .get_match(&flag_invalid_override, None, None, None, &None)
            .unwrap();

        // The condition matches but has an invalid variant override,
        // so it should fall back to hash-based variant computation
        assert!(result_invalid.matches);
        assert!(result_invalid.variant.is_some()); // Will be either "control" or "test" based on hash
    }

    #[tokio::test]
    async fn test_feature_flag_with_holdout_filter() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // example_id is outside 70% holdout
        let _person1 = context
            .insert_person(
                team.id,
                "example_id".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        // example_id2 is within 70% holdout
        let _person2 = context
            .insert_person(
                team.id,
                "example_id2".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let multivariate_json = MultivariateFlagOptions {
            variants: vec![
                MultivariateFlagVariant {
                    key: "first-variant".to_string(),
                    name: Some("First Variant".to_string()),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "second-variant".to_string(),
                    name: Some("Second Variant".to_string()),
                    rollout_percentage: 25.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "third-variant".to_string(),
                    name: Some("Third Variant".to_string()),
                    rollout_percentage: 25.0,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };

        let flag_with_holdout = mock!(FeatureFlag,
            team_id: team.id,
            name: "Flag with holdout".mock_into(),
            key: "flag-with-gt-filter".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 70.0,
                    ..Default::default()
                }),
                multivariate: Some(multivariate_json.clone()),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let other_flag_with_holdout = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            name: "Other flag with holdout".mock_into(),
            key: "other-flag-with-gt-filter".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 70.0,
                    ..Default::default()
                }),
                multivariate: Some(multivariate_json.clone()),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let flag_without_holdout = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            name: "Flag".mock_into(),
            key: "other-flag-without-holdout-with-gt-filter".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 0.0,
                    ..Default::default()
                }),
                multivariate: Some(multivariate_json),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // regular flag evaluation when outside holdout
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "example_id".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag_with_holdout])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag_with_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("second-variant".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);

        // Test inside holdout behavior - should get holdout variant override
        let router2 = context.create_postgres_router();
        let mut matcher2 = FeatureFlagMatcher::new(
            "example_id2".to_string(),
            None, // device_id
            team.id,
            router2,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher2
            .prepare_flag_evaluation_state(&[
                &flag_with_holdout,
                &flag_without_holdout,
                &other_flag_with_holdout,
            ])
            .await
            .unwrap();

        let result = matcher2
            .get_match(&flag_with_holdout, None, None, None, &None)
            .unwrap();

        assert!(result.matches);
        assert_eq!(result.variant, Some("holdout-1".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::HoldoutConditionValue);

        // same should hold true for a different feature flag when within holdout
        let result = matcher2
            .get_match(&other_flag_with_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("holdout-1".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::HoldoutConditionValue);

        // Test with matcher1 (outside holdout) to verify different variants
        let result = matcher
            .get_match(&other_flag_with_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("third-variant".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);

        // when holdout exists but is zero, should default to regular flag evaluation
        let result = matcher
            .get_match(&flag_without_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("second-variant".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);

        let result = matcher2
            .get_match(&flag_without_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("second-variant".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_feature_flag_with_new_holdout_format() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // example_id is outside 70% holdout, example_id2 is within
        let _person1 = context
            .insert_person(
                team.id,
                "example_id".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let _person2 = context
            .insert_person(
                team.id,
                "example_id2".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let multivariate_json = MultivariateFlagOptions {
            variants: vec![
                MultivariateFlagVariant {
                    key: "first-variant".to_string(),
                    name: Some("First Variant".to_string()),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "second-variant".to_string(),
                    name: Some("Second Variant".to_string()),
                    rollout_percentage: 25.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "third-variant".to_string(),
                    name: Some("Third Variant".to_string()),
                    rollout_percentage: 25.0,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };

        // holdout field with id and exclusion_percentage
        let flag_with_new_holdout = mock!(FeatureFlag,
            team_id: team.id,
            name: "Flag with new holdout".mock_into(),
            key: "flag-with-gt-filter".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],

                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 70.0,
                    ..Default::default()
                }),
                multivariate: Some(multivariate_json.clone()),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Outside holdout — should get a regular variant
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "example_id".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag_with_new_holdout])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag_with_new_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("second-variant".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);

        // Inside holdout — should get holdout-{id} variant
        let router2 = context.create_postgres_router();
        let mut matcher2 = FeatureFlagMatcher::new(
            "example_id2".to_string(),
            None,
            team.id,
            router2,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher2
            .prepare_flag_evaluation_state(&[&flag_with_new_holdout])
            .await
            .unwrap();

        let result = matcher2
            .get_match(&flag_with_new_holdout, None, None, None, &None)
            .unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("holdout-1".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::HoldoutConditionValue);
    }

    #[tokio::test]
    async fn test_feature_flag_holdout_new_format_takes_precedence() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // example_id2 is within 70% holdout
        let _person = context
            .insert_person(
                team.id,
                "example_id2".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let multivariate_json = MultivariateFlagOptions {
            variants: vec![
                MultivariateFlagVariant {
                    key: "first-variant".to_string(),
                    name: Some("First Variant".to_string()),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
                MultivariateFlagVariant {
                    key: "second-variant".to_string(),
                    name: Some("Second Variant".to_string()),
                    rollout_percentage: 50.0,
                    ..Default::default()
                },
            ],
            ..Default::default()
        };

        // Both formats present — new `holdout` should take precedence.
        // holdout says id=42, holdout_groups says variant="holdout" (legacy).
        // The variant returned should be "holdout-42" (from new format), not "holdout" (from legacy).
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag-both-formats".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                holdout: Some(Holdout {
                    id: 42,
                    exclusion_percentage: 70.0,
                    ..Default::default()
                }),
                multivariate: Some(multivariate_json),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "example_id2".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(result.matches);
        assert_eq!(result.variant, Some("holdout-42".to_string()));
        assert_eq!(result.reason, FeatureFlagMatchReason::HoldoutConditionValue);
    }

    #[tokio::test]
    async fn test_feature_flag_with_new_holdout_format_zero_percent() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let _person = context
            .insert_person(
                team.id,
                "example_id2".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag-zero-holdout".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],

                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 0.0,
                    ..Default::default()
                }),
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: None,
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: None,
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // 0% exclusion — nobody is held out, should get a regular variant
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "example_id2".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(result.matches);
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
        assert!(
            result.variant == Some("control".to_string())
                || result.variant == Some("test".to_string()),
            "Expected a regular variant, got {:?}",
            result.variant
        );
    }

    #[tokio::test]
    async fn test_feature_flag_with_new_holdout_format_hundred_percent() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let _person = context
            .insert_person(
                team.id,
                "example_id".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let _person2 = context
            .insert_person(
                team.id,
                "example_id2".to_string(),
                Some(json!({"$some_prop": 5})),
            )
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag-full-holdout".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "$some_prop".to_string(),
                        value: Some(json!(4)),
                        operator: Some(OperatorType::Gt),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],

                holdout: Some(Holdout {
                    id: 1,
                    exclusion_percentage: 100.0,
                    ..Default::default()
                }),
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: None,
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: None,
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // 100% exclusion — everyone is held out, both users should get holdout variant
        for distinct_id in ["example_id", "example_id2"] {
            let router = context.create_postgres_router();
            let mut matcher = FeatureFlagMatcher::new(
                distinct_id.to_string(),
                None,
                team.id,
                router,
                cohort_cache.clone(),
                empty_group_type_cache(),
                None,
            );

            matcher
                .prepare_flag_evaluation_state(&[&flag])
                .await
                .unwrap();

            let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
            assert!(result.matches);
            assert_eq!(result.variant, Some("holdout-1".to_string()));
            assert_eq!(result.reason, FeatureFlagMatchReason::HoldoutConditionValue);
        }
    }

    #[tokio::test]
    async fn test_variants() {
        // Ported from posthog/test/test_feature_flag.py test_variants
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = FeatureFlag {
            id: 1,
            team_id: team.id,
            name: Some("Beta feature".to_string()),
            key: "beta-feature".to_string(),
            has_experiment: false,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: None,
                    variant: None,
                    ..Default::default()
                }],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: Some("First Variant".to_string()),
                            key: "first-variant".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Second Variant".to_string()),
                            key: "second-variant".to_string(),
                            rollout_percentage: 25.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Third Variant".to_string()),
                            key: "third-variant".to_string(),
                            rollout_percentage: 25.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(false),
            version: Some(1),
            evaluation_runtime: Some("all".to_string()),
            evaluation_tags: None,
            bucketing_identifier: None,
        };

        // Test user "11" - should get first-variant
        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            "11".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert_eq!(
            result,
            FeatureFlagMatch {
                matches: true,
                variant: Some("first-variant".to_string()),
                reason: FeatureFlagMatchReason::ConditionMatch,
                condition_index: Some(0),
                payload: None,
                evaluation_v2: None,
            }
        );

        // Test user "example_id" - should get second-variant
        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            "example_id".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert_eq!(
            result,
            FeatureFlagMatch {
                matches: true,
                variant: Some("second-variant".to_string()),
                reason: FeatureFlagMatchReason::ConditionMatch,
                condition_index: Some(0),
                payload: None,
                evaluation_v2: None,
            }
        );

        // Test user "3" - should get third-variant
        let router = context.create_postgres_router();
        let matcher = FeatureFlagMatcher::new(
            "3".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert_eq!(
            result,
            FeatureFlagMatch {
                matches: true,
                variant: Some("third-variant".to_string()),
                reason: FeatureFlagMatchReason::ConditionMatch,
                condition_index: Some(0),
                payload: None,
                evaluation_v2: None,
            }
        );
    }

    #[tokio::test]
    async fn test_static_cohort_evaluation_skips_dependency_graph() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Insert a static cohort
        let cohort = context
            .insert_cohort(
                team.id,
                Some("Static Cohort".to_string()),
                json!({}), // Static cohorts don't have property filters
                true,      // is_static = true
            )
            .await
            .unwrap();

        // Insert a person
        let distinct_id = "static_user".to_string();
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "static@user.com"})),
            )
            .await
            .unwrap();

        // Get person ID and add to cohort
        let person_id = context
            .get_person_id_by_distinct_id(team.id, &distinct_id)
            .await
            .unwrap();
        context
            .add_person_to_cohort(cohort.id, person_id)
            .await
            .unwrap();

        // Define a flag that references the static cohort
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "id".to_string(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort,
                        group_type_index: None,
                        negation: Some(false),
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        // This should not throw DependencyNotFound because we skip dependency graph evaluation for static cohorts
        let result = matcher.get_match(&flag, None, None, None, &None);
        assert!(result.is_ok(), "Should not throw DependencyNotFound error");

        let match_result = result.unwrap();
        assert!(match_result.matches, "User should match the static cohort");
    }

    #[tokio::test]
    async fn test_no_person_id_with_overrides() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("test@example.com")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let person_property_overrides =
            HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "nonexistent_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                Some(person_property_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        // Should succeed because we have overrides
        assert!(!result.errors_while_computing_flags);
        let flag_details = result.flags.get("test_flag").unwrap();
        assert!(flag_details.enabled);
    }

    #[tokio::test]
    async fn test_numeric_group_keys() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Set up group type mapping cache with the correct mapping
        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        // Test with numeric group key
        let groups_numeric = HashMap::from([("organization".to_string(), json!(123))]);
        let router = context.create_postgres_router();
        let mut matcher_numeric = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups_numeric),
        );

        matcher_numeric
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result_numeric = matcher_numeric
            .get_match(&flag, None, None, None, &None)
            .unwrap();

        // Test with string group key (same value)
        let groups_string = HashMap::from([("organization".to_string(), json!("123"))]);
        let router2 = context.create_postgres_router();
        let mut matcher_string = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router2,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups_string),
        );

        matcher_string
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result_string = matcher_string
            .get_match(&flag, None, None, None, &None)
            .unwrap();

        // Both should match and produce the same result
        assert!(result_numeric.matches, "Numeric group key should match");
        assert!(result_string.matches, "String group key should match");
        assert_eq!(
            result_numeric.matches, result_string.matches,
            "String and numeric group keys should produce the same match result"
        );
        assert_eq!(
            result_numeric.reason, result_string.reason,
            "String and numeric group keys should produce the same match reason"
        );

        // Test with a float value to ensure it works too
        let groups_float = HashMap::from([("organization".to_string(), json!(123.0))]);
        let router3 = context.create_postgres_router();
        let mut matcher_float = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router3,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups_float),
        );

        matcher_float
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result_float = matcher_float
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        assert!(result_float.matches, "Float group key should match");

        // Test with invalid group key type (should use empty string and not match this specific case)
        let groups_bool = HashMap::from([("organization".to_string(), json!(true))]);
        let router4 = context.create_postgres_router();
        let mut matcher_bool = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            router4,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups_bool),
        );

        matcher_bool
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result_bool = matcher_bool
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        // Boolean group key should use empty string identifier, which returns hash 0.0, making flag evaluate to false
        assert!(
            !result_bool.matches,
            "Boolean group key should not match due to empty identifier"
        );
    }

    #[tokio::test]
    async fn test_filters_with_distinct_id_exact() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        let distinct_id = "user_distinct_id".to_string();
        context
            .insert_person(team.id, distinct_id.clone(), None)
            .await
            .expect("Failed to insert person");

        let flag: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "flag1",
                "key": "flag1",
                "active": true,
                "filters": {
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "distinct_id",
                                    "type": "person",
                                    "value": [
                                         distinct_id.clone()
                                    ],
                                    "operator": "exact"
                                }
                            ],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Matcher for a matching distinct_id
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();
        assert!(!result.errors_while_computing_flags);
        assert_eq!(
            result.flags.get("flag1").unwrap().to_value(),
            FlagValue::Boolean(true)
        );
    }

    fn build_device_bucketing_flag(team_id: TeamId) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            name: "device flag".mock_into(),
            key: "device-flag".mock_into(),
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup,
                    properties: None,
                    rollout_percentage: Some(50.0)
                )],
                ..Default::default()
            },
            ensure_experience_continuity: Some(true),
            bucketing_identifier: "device_id".mock_into()
        )
    }

    #[tokio::test]
    async fn test_device_id_bucketing_uses_device_identifier() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let flag = build_device_bucketing_flag(team.id);

        // device-high hashes to ~0.27 (< 0.5), so rollout should match regardless of distinct_id
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "distinct-alpha".to_string(),
            Some("device-high".to_string()),
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let high_device_result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(
            high_device_result.matches,
            "device-high hash should fall inside rollout"
        );

        // Changing distinct_id with the same device_id should not change the outcome
        let router = context.create_postgres_router();
        let mut matcher_same_device = FeatureFlagMatcher::new(
            "distinct-beta".to_string(),
            Some("device-high".to_string()),
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher_same_device
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let same_device_result = matcher_same_device
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        assert_eq!(
            high_device_result.matches, same_device_result.matches,
            "device hashing should ignore distinct_id changes"
        );

        // device-low hashes to ~0.74 (> 0.5), so rollout should not match
        let router = context.create_postgres_router();
        let mut matcher_low = FeatureFlagMatcher::new(
            "distinct-gamma".to_string(),
            Some("device-low".to_string()),
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher_low
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let low_device_result = matcher_low
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        assert!(
            !low_device_result.matches,
            "device-low hash should fall outside rollout"
        );
    }

    #[tokio::test]
    async fn test_device_id_bucketing_returns_false_when_missing_device() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let flag = build_device_bucketing_flag(team.id);

        // Without a device_id, the flag should evaluate to false (no distinct_id fallback).
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "distinct-foo".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let match_without_device = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(
            !match_without_device.matches,
            "missing device_id should always evaluate to false for device_id bucketing"
        );

        // Empty string device_id should also evaluate to false.
        let router = context.create_postgres_router();
        let mut matcher_high = FeatureFlagMatcher::new(
            "distinct-high".to_string(),
            Some(String::new()),
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher_high
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let high_distinct_result = matcher_high
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        assert!(
            !high_distinct_result.matches,
            "empty device_id should evaluate to false for device_id bucketing"
        );
    }

    #[tokio::test]
    async fn test_device_id_bucketing_matches_full_rollout_without_device() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "device-flag-full-rollout".mock_into(),
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup,
                    properties: Some(vec![mock!(PropertyFilter,
                        key: "plan".mock_into(),
                        value: Some(json!("pro")),
                        prop_type: PropertyType::Person
                    )]),
                    rollout_percentage: Some(100.0)
                )],
                ..Default::default()
            },
            bucketing_identifier: "device_id".mock_into()
        );

        let mut person_properties = HashMap::new();
        person_properties.insert("plan".to_string(), json!("pro"));

        let matcher = FeatureFlagMatcher::new(
            "distinct-foo".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let result = matcher
            .get_match(&flag, Some(&person_properties), None, None, &None)
            .unwrap();

        assert!(
            result.matches,
            "a condition at 100% rollout needs no bucket, so a missing device_id must not withhold it"
        );
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_device_id_bucketing_matches_pinned_variant_without_device() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        // The variants need the hash, but the condition pins one, so nothing is hashed.
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "device-flag-pinned-variant".mock_into(),
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup,
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: Some("control".to_string())
                )],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: None,
                            key: "control".to_string(),
                            rollout_percentage: 40.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: None,
                            key: "test".to_string(),
                            rollout_percentage: 60.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                ..Default::default()
            },
            bucketing_identifier: "device_id".mock_into()
        );

        let matcher = FeatureFlagMatcher::new(
            "distinct-foo".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            result.matches,
            "a pinned variant needs no bucket, so a missing device_id must not withhold it"
        );
        assert_eq!(result.variant, Some("control".to_string()));
    }

    #[tokio::test]
    async fn test_device_id_bucketing_withholds_unpinned_variant_without_device() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        // The percentages leave part of the range unassigned, so the hash picks between
        // "test" and no variant. The variant-sum rule does not reject this today.
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "device-flag-short-variants".mock_into(),
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup,
                    properties: None,
                    rollout_percentage: Some(100.0)
                )],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![MultivariateFlagVariant {
                        name: None,
                        key: "test".to_string(),
                        rollout_percentage: 50.0,
                        ..Default::default()
                    }],
                    ..Default::default()
                }),
                ..Default::default()
            },
            bucketing_identifier: "device_id".mock_into()
        );

        let matcher = FeatureFlagMatcher::new(
            "distinct-foo".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert!(
            !result.matches,
            "an unpinned variant reads the hash, so it must not fall back to distinct_id"
        );
        assert_eq!(result.reason, FeatureFlagMatchReason::OutOfRolloutBound);
    }

    #[tokio::test]
    async fn test_distinct_id_bucketing_ignores_device_id() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let mut flag = build_device_bucketing_flag(team.id);
        flag.bucketing_identifier = Some("distinct_id".to_string());

        // distinct-high hashes to > 50%, so rollout should be false even though device-high would match.
        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "distinct-high".to_string(),
            Some("device-high".to_string()),
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );
        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let high_distinct_result = matcher.get_match(&flag, None, None, None, &None).unwrap();
        assert!(
            !high_distinct_result.matches,
            "distinct-id bucketing should ignore device_id input"
        );

        // distinct-foo hashes to < 50%, so rollout should be true regardless of device_id.
        let router = context.create_postgres_router();
        let mut matcher_low = FeatureFlagMatcher::new(
            "distinct-foo".to_string(),
            Some("device-low".to_string()),
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher_low
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();
        let low_distinct_result = matcher_low
            .get_match(&flag, None, None, None, &None)
            .unwrap();
        assert!(
            low_distinct_result.matches,
            "distinct-id bucketing should follow the distinct hash even when device_id exists"
        );
    }

    #[tokio::test]
    async fn test_partial_property_overrides_fallback_behavior() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let distinct_id = "test_user".to_string();

        // Insert person with specific properties in DB that would match condition 1
        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({
                    "app_version": "1.3.6",
                    "focus": "all-of-the-above",
                    "os": "iOS",
                    "email": "test@example.com"
                })),
            )
            .await
            .expect("Failed to insert person");

        // Create a flag with two conditions similar to the user's example
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 1: Requires app_version, focus, os
                    FlagPropertyGroup {
                        properties: Some(vec![
                            PropertyFilter {
                                key: "app_version".to_string(),
                                value: Some(json!("1\\.[23456789]\\.\\d{1,2}")),
                                operator: Some(OperatorType::Regex),
                                prop_type: PropertyType::Person,
                                group_type_index: None,
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                            PropertyFilter {
                                key: "focus".to_string(),
                                value: Some(json!(["become-more-active", "all-of-the-above"])),
                                operator: Some(OperatorType::Exact),
                                prop_type: PropertyType::Person,
                                group_type_index: None,
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                            PropertyFilter {
                                key: "os".to_string(),
                                value: Some(json!(["iOS"])),
                                operator: Some(OperatorType::Exact),
                                prop_type: PropertyType::Person,
                                group_type_index: None,
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                        ]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                    // Condition 2: Requires only email (100% rollout)
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!(["flag-test@example.com"])),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Test case 1: Partial overrides - missing 'focus' property
        // This should fall back to DB for condition 1, but condition 2 should use overrides and not match
        let partial_overrides = HashMap::from([
            ("os".to_string(), json!("iOS")),
            ("app_version".to_string(), json!("1.3.6")),
            ("email".to_string(), json!("override-test@example.com")), // Different email, won't match condition 2
        ]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        reset_fetch_calls_count();

        let result = matcher
            .evaluate_all_feature_flags(
                flags.clone(),
                Some(partial_overrides.clone()),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let fetch_calls = get_fetch_calls_count();
        assert_eq!(
            fetch_calls,
            1,
            "Expected fetch_and_locally_cache_all_relevant_properties to be called exactly 1 time, but it was called {fetch_calls} times",
        );
        assert!(!result.errors_while_computing_flags);
        // The flag should evaluate using DB properties for condition 1 (which has focus="all-of-the-above")
        // and overrides for condition 2 (which won't match the email).
        let flag_result = result.flags.get(&flag.key).unwrap();
        assert!(flag_result.enabled);

        // Test case 2: Complete overrides for condition 2
        // This should use overrides and match condition 2
        let complete_overrides_match = HashMap::from([
            ("email".to_string(), json!("flag-test@example.com")), // Matches condition 2
        ]);

        let router2 = context.create_postgres_router();
        let mut matcher2 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router2,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result2 = matcher2
            .evaluate_all_feature_flags(
                flags.clone(),
                Some(complete_overrides_match),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result2.errors_while_computing_flags);
        let flag_result2 = result2.flags.get(&flag.key).unwrap();

        // Should match condition 2 since email matches and rollout is 100%
        assert!(flag_result2.enabled);

        // Test case 3: Complete overrides for condition 2 with non-matching value
        // This should use overrides and not match condition 2
        let complete_overrides_no_match = HashMap::from([
            ("email".to_string(), json!("wrong@email.com")), // Doesn't match either email condition
        ]);

        let router3 = context.create_postgres_router();
        let mut matcher3 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router3,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result3 = matcher3
            .evaluate_all_feature_flags(
                flags.clone(),
                Some(complete_overrides_no_match),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result3.errors_while_computing_flags);
        let flag_result3 = result3.flags.get(&flag.key).unwrap();
        assert!(flag_result3.enabled); // Should be true because condition 1 matches (email override doesn't affect condition 1 properties)

        // Should not match condition 2 since email doesn't match, but condition 1 still matches
        // because it only depends on app_version, focus, and os (which come from DB and still match)

        // Test case 4: Complete overrides with all properties for condition 1
        let complete_overrides_condition1 = HashMap::from([
            ("app_version".to_string(), json!("1.3.6")),
            ("focus".to_string(), json!("all-of-the-above")), // Now includes focus
            ("os".to_string(), json!("iOS")),
        ]);

        let router4 = context.create_postgres_router();
        let mut matcher4 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router4,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result4 = matcher4
            .evaluate_all_feature_flags(
                flags.clone(),
                Some(complete_overrides_condition1),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result4.errors_while_computing_flags);
        let flag_result4 = result4.flags.get(&flag.key).unwrap();
        assert!(flag_result4.enabled);

        // Test case 5: case 1 with 'focus' listed known absent.
        let mut matcher5 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .with_known_absent_properties(known_absent_person(&["focus"]));

        reset_fetch_calls_count();
        let result5 = matcher5
            .evaluate_all_feature_flags(
                flags,
                Some(partial_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert_eq!(
            get_fetch_calls_count(),
            0,
            "a known-absent key counts as supplied, so no person fetch is needed"
        );
        assert!(!result5.errors_while_computing_flags);
        assert!(
            !result5.flags.get(&flag.key).unwrap().enabled,
            "known-absent 'focus' must not match the stored value"
        );
    }

    #[tokio::test]
    async fn test_partial_group_property_overrides_fallback_behavior() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let distinct_id = "test_user".to_string();

        // Insert person (required for group flag evaluation)
        context
            .insert_person(team.id, distinct_id.clone(), None)
            .await
            .expect("Failed to insert person");

        // Create a group with specific properties in DB that would match condition 1
        context
            .create_group(
                team.id,
                "organization",
                "test_org_123",
                json!({
                    "plan": "enterprise",
                    "region": "us-east-1",
                    "feature_access": "full",
                    "billing_email": "billing@testorg.com"
                }),
            )
            .await
            .expect("Failed to create group");

        // Create a group flag with two conditions similar to the person property test
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 1: Requires plan, region, feature_access (group properties)
                    FlagPropertyGroup {
                        properties: Some(vec![
                            PropertyFilter {
                                key: "plan".to_string(),
                                value: Some(json!(["enterprise", "pro"])),
                                operator: Some(OperatorType::Exact),
                                prop_type: PropertyType::Group,
                                group_type_index: Some(1), // organization type
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                            PropertyFilter {
                                key: "region".to_string(),
                                value: Some(json!("us-.*")),
                                operator: Some(OperatorType::Regex),
                                prop_type: PropertyType::Group,
                                group_type_index: Some(1),
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                            PropertyFilter {
                                key: "feature_access".to_string(),
                                value: Some(json!(["full", "premium"])),
                                operator: Some(OperatorType::Exact),
                                prop_type: PropertyType::Group,
                                group_type_index: Some(1),
                                negation: None,
                                compiled_regex: None,
                                extra: Default::default(),
                            },
                        ]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                    // Condition 2: Requires only billing_email (100% rollout)
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "billing_email".to_string(),
                            value: Some(json!(["special-billing@testorg.com"])),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        ..Default::default()
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: Some(1), // This is a group-based flag
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Set up group type mappings
        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("test_org_123"))]);

        // Test case 1: Partial group overrides - missing 'feature_access' property
        // This should fall back to DB for condition 1, but condition 2 should use overrides and not match
        let partial_group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                ("plan".to_string(), json!("enterprise")),
                ("region".to_string(), json!("us-east-1")),
                (
                    "billing_email".to_string(),
                    json!("override-billing@testorg.com"),
                ), // Different email, won't match condition 2
                   // Missing 'feature_access' - should fall back to DB
            ]),
        )]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups.clone()),
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        let result = matcher
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                Some(partial_group_overrides.clone()),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        // The flag should evaluate using DB properties for condition 1 (which has feature_access="full")
        // and overrides for condition 2 (which won't match the billing_email).
        let flag_result = result.flags.get(&flag.key).unwrap();
        assert!(flag_result.enabled);

        // Test case 2: Complete group overrides for condition 2
        // This should use overrides and match condition 2
        let complete_group_overrides_match = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                (
                    "billing_email".to_string(),
                    json!("special-billing@testorg.com"),
                ), // Matches condition 2
            ]),
        )]);

        let router2 = context.create_postgres_router();
        let mut matcher2 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router2,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups.clone()),
        );

        let result2 = matcher2
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                Some(complete_group_overrides_match),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result2.errors_while_computing_flags);
        let flag_result2 = result2.flags.get(&flag.key).unwrap();

        // Should match condition 2 since billing_email matches and rollout is 100%
        assert!(flag_result2.enabled);

        // Test case 3: Complete group overrides for condition 2 with non-matching value
        // This should use overrides and not match condition 2
        let complete_group_overrides_no_match = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                (
                    "billing_email".to_string(),
                    json!("wrong-billing@testorg.com"),
                ), // Doesn't match condition 2
            ]),
        )]);

        let router3 = context.create_postgres_router();
        let mut matcher3 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router3,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups.clone()),
        );

        let result3 = matcher3
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                Some(complete_group_overrides_no_match),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result3.errors_while_computing_flags);
        let flag_result3 = result3.flags.get(&flag.key).unwrap();
        assert!(flag_result3.enabled); // Should be true because condition 1 matches (billing_email override doesn't affect condition 1 properties)

        // Test case 4: Complete group overrides with all properties for condition 1
        let complete_group_overrides_condition1 = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                ("plan".to_string(), json!("enterprise")),
                ("region".to_string(), json!("us-east-1")),
                ("feature_access".to_string(), json!("full")), // Now includes feature_access
            ]),
        )]);

        let router4 = context.create_postgres_router();
        let mut matcher4 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router4,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups.clone()),
        );

        let result4 = matcher4
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                Some(complete_group_overrides_condition1),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result4.errors_while_computing_flags);
        let flag_result4 = result4.flags.get(&flag.key).unwrap();
        assert!(flag_result4.enabled);

        // Test case 5: Mixed overrides - some properties sufficient for fast path, others require DB merge
        let mixed_group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                ("plan".to_string(), json!("pro")), // Different plan but still matches condition 1
                ("region".to_string(), json!("us-west-2")), // Different region but still matches regex
                // Missing feature_access - will need DB merge for condition 1
                (
                    "billing_email".to_string(),
                    json!("special-billing@testorg.com"),
                ), // Matches condition 2 exactly
            ]),
        )]);

        let router5 = context.create_postgres_router();
        let mut matcher5 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            router5,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups.clone()),
        );

        let result5 = matcher5
            .evaluate_all_feature_flags(
                flags.clone(),
                None,
                Some(mixed_group_overrides),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result5.errors_while_computing_flags);
        let flag_result5 = result5.flags.get(&flag.key).unwrap();
        // Should match because:
        // - Condition 1: plan=pro (matches), region=us-west-2 (matches regex), feature_access=full (from DB merge)
        // - Condition 2: billing_email matches exactly
        assert!(flag_result5.enabled);

        let mut matcher6 = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups),
        )
        .with_known_absent_properties(known_absent_group("organization", &["feature_access"]));

        let result6 = matcher6
            .evaluate_all_feature_flags(
                flags,
                None,
                Some(partial_group_overrides),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result6.errors_while_computing_flags);
        assert!(
            !result6.flags.get(&flag.key).unwrap().enabled,
            "known-absent 'feature_access' must not match the stored value"
        );
    }

    #[tokio::test]
    async fn test_condition_evaluation_order_with_variant_overrides() {
        // Unlike decide, we don't sort conditions with variant overrides to the top.
        // This test ensures that the order is maintained regardless of the presence of a variant override.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team");

        // Create a flag with:
        // 1. First condition: specific user match (no variant override)
        // 2. Second condition: catch-all with variant="test"
        let flag = FeatureFlag {
            id: 1,
            team_id: team.id,
            name: Some("Test Order Flag".to_string()),
            key: "test_order_flag".to_string(),
            has_experiment: false,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        variant: None, // No variant override
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("specific@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        ..Default::default()
                    },
                    FlagPropertyGroup {
                        variant: Some("test".to_string()), // Has variant override
                        properties: Some(vec![]),          // Catch-all
                        rollout_percentage: Some(100.0),
                        ..Default::default()
                    },
                ],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: Some("Control".to_string()),
                            rollout_percentage: 100.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: Some("Test".to_string()),
                            rollout_percentage: 0.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            deleted: false,
            active: true,
            ensure_experience_continuity: Some(false),
            version: Some(1),
            evaluation_runtime: Some("all".to_string()),
            evaluation_tags: None,
            bucketing_identifier: None,
        };

        let router = context.create_postgres_router();

        // Test 1: User with email "specific@example.com" should match first condition
        let matcher = FeatureFlagMatcher::new(
            "specific_user".to_string(),
            None, // device_id
            team.id,
            router.clone(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        // Pass email as a property override to avoid database lookup
        let mut user_properties = HashMap::new();
        user_properties.insert("email".to_string(), json!("specific@example.com"));

        let result = matcher
            .get_match(&flag, Some(&user_properties), None, None, &None)
            .unwrap();
        assert!(result.matches, "Flag should match for specific user");
        assert_eq!(
            result.variant,
            Some("control".to_string()),
            "Specific user should get 'control' from multivariate rollout (100% control), not 'test' from catch-all"
        );
        assert_eq!(
            result.condition_index,
            Some(0),
            "Should match first condition (index 0)"
        );

        // Test 2: Different user should match second condition (catch-all)
        let matcher2 = FeatureFlagMatcher::new(
            "other_user".to_string(),
            None, // device_id
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let mut other_properties = HashMap::new();
        other_properties.insert("email".to_string(), json!("other@example.com"));

        let result2 = matcher2
            .get_match(&flag, Some(&other_properties), None, None, &None)
            .unwrap();
        assert!(result2.matches, "Flag should match for other user");
        assert_eq!(
            result2.variant,
            Some("test".to_string()),
            "Other user should get 'test' from catch-all variant override"
        );
        assert_eq!(
            result2.condition_index,
            Some(1),
            "Should match second condition (index 1)"
        );
    }

    // Paused time makes the elapsed assertion exact: the runtime jumps straight to each timer.
    #[rstest::rstest]
    #[case::hash_key_read(true, None, "get_hash_key_overrides", "both")]
    #[case::hash_key_check(
        true,
        Some("anon_distinct_id"),
        "should_write_hash_key_override",
        "both"
    )]
    #[case::group_type_lookup(false, None, "fetch_group_type_mapping", "evaluation")]
    #[tokio::test(start_paused = true)]
    async fn test_stalled_persons_db_degrades_within_one_deadline(
        #[case] with_continuity_flag: bool,
        #[case] anon_distinct_id: Option<&str>,
        #[case] first_stopped_call: &str,
        #[case] expected_db_prep_needs: &str,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let stalled_db = Arc::new(StalledPgClient::default());
        let router = PostgresRouter::new(
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
        );
        let deadline = Duration::from_millis(500);
        let mut matcher = FeatureFlagMatcher::new(
            "stalled_user".to_string(),
            None,
            1,
            router,
            Arc::new(CohortCacheManager::new(stalled_db.clone(), None, None)),
            Arc::new(GroupTypeCacheManager::new(stalled_db.clone(), None, None)),
            Some(HashMap::from([("project".to_string(), json!("p1"))])),
        )
        .with_persons_db_deadline(Some(tokio::time::Instant::now() + deadline));

        let rollout_flag = mock!(FeatureFlag, id: 1, key: "rollout_flag".mock_into());
        let person_flag = mock!(FeatureFlag,
            id: 2,
            key: "person_flag".mock_into(),
            filters: mock!(PropertyFilter,
                key: "email".mock_into(),
                value: Some(json!("user@example.com")),
                prop_type: PropertyType::Person
            ).mock_into()
        );
        let continuity_flag = mock!(FeatureFlag,
            id: 3,
            key: "continuity_flag".mock_into(),
            ensure_experience_continuity: Some(true)
        );
        let group_flag = mock!(FeatureFlag,
            id: 4,
            key: "group_flag".mock_into(),
            filters: mock!(FlagFilters, aggregation_group_type_index: Some(0))
        );
        // A failed group type lookup keeps this flag out of DB preparation, so the failed
        // properties fetch does not fail it.
        let group_filter_flag = mock!(FeatureFlag,
            id: 5,
            key: "group_filter_flag".mock_into(),
            filters: mock!(PropertyFilter,
                key: "tier".mock_into(),
                value: Some(json!("enterprise")),
                prop_type: PropertyType::Group,
                group_type_index: Some(0)
            ).mock_into()
        );
        let mut flag_list = vec![rollout_flag, person_flag, group_flag, group_filter_flag];
        if with_continuity_flag {
            flag_list.push(continuity_flag);
        }
        let mut flags = flag_list_with_metadata(flag_list);
        // Preloaded cohorts keep the cohort definitions lookup off the stalled pool.
        flags.cohorts = Some(Arc::from(Vec::new()));

        let start = tokio::time::Instant::now();
        let (response, log) = run_with_canonical_log(
            FlagsCanonicalLogLine::new(Uuid::new_v4(), "127.0.0.1".to_string()),
            tokio::time::timeout(
                Duration::from_secs(60),
                matcher.evaluate_all_feature_flags(
                    flags,
                    None,
                    None,
                    anon_distinct_id.map(str::to_string),
                    Uuid::new_v4(),
                    None,
                    false,
                ),
            ),
        )
        .await;
        let response = response
            .expect("a stalled persons DB must not stall flag evaluation")
            .unwrap();
        let elapsed = start.elapsed();

        assert!(response.errors_while_computing_flags);
        assert_eq!(
            response.flags["rollout_flag"].to_value(),
            FlagValue::Boolean(true)
        );
        assert_eq!(
            response.flags["person_flag"].reason.code,
            "timeout:persons_db_deadline"
        );
        assert_eq!(
            response.flags["group_filter_flag"].reason.code,
            "timeout:persons_db_deadline"
        );
        assert_eq!(
            response
                .flags
                .get("continuity_flag")
                .map(|flag| flag.reason.code.as_str()),
            with_continuity_flag.then_some("hash_key_override_error")
        );
        assert!(
            elapsed < deadline * 2,
            "the hash key lookup, the group type lookup, and the properties fetch share one deadline, took {elapsed:?}"
        );
        // Read before `counter_total`, because a snapshot clears the histogram samples it returns.
        assert_eq!(
            db_prep_samples(&snapshotter),
            [(
                ["postgres", expected_db_prep_needs, "error"].map(String::from),
                500.0
            )],
            "the duration covers both arms of the join, and each stops at the deadline"
        );
        // The hash key lookup runs alongside the group type lookup, so both take a connection
        // before the deadline. The properties fetch starts after it and must not take one.
        assert_eq!(
            stalled_db.connection_requests.load(Ordering::SeqCst),
            if with_continuity_flag { 2 } else { 1 },
            "a persons call that starts after the deadline must not take a connection"
        );
        assert_eq!(log.persons_db_deadline_exceeded, Some(first_stopped_call));
        assert!(log.outcome_marks.needs_persons());
        assert!(log.outcome_marks.degraded());
        for operation in [first_stopped_call, "fetch_properties"] {
            assert_eq!(
                counter_total(
                    &snapshotter,
                    FLAG_DATABASE_ERROR_COUNTER,
                    &[
                        ("timeout_type", "persons_db_deadline"),
                        ("operation", operation)
                    ],
                ),
                1,
                "{operation} stop counted once"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn test_db_free_flags_do_not_need_persons() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let stalled_db = Arc::new(StalledPgClient::default());
        let router = PostgresRouter::new(
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
        );
        let mut matcher = FeatureFlagMatcher::new(
            "db_free_user".to_string(),
            None,
            1,
            router,
            Arc::new(CohortCacheManager::new(stalled_db.clone(), None, None)),
            Arc::new(GroupTypeCacheManager::new(stalled_db.clone(), None, None)),
            None,
        );
        let flags = flag_list_with_metadata(vec![
            mock!(FeatureFlag, id: 1, key: "rollout_flag".mock_into()),
        ]);

        let (response, log) = run_with_canonical_log(
            FlagsCanonicalLogLine::new(Uuid::new_v4(), "127.0.0.1".to_string()),
            tokio::time::timeout(
                Duration::from_secs(60),
                matcher.evaluate_all_feature_flags(
                    flags,
                    None,
                    None,
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                ),
            ),
        )
        .await;
        response
            .expect("database-free flags must not wait on the database")
            .unwrap();

        assert_eq!(stalled_db.connection_requests.load(Ordering::SeqCst), 0);
        assert!(!log.outcome_marks.needs_persons());
        assert!(!log.outcome_marks.degraded());
        assert_eq!(db_prep_labels(&snapshotter), Vec::<[String; 3]>::new());
    }

    #[tokio::test(start_paused = true)]
    async fn test_db_prep_duration_keeps_fractions_of_a_millisecond() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let unused_db = Arc::new(StalledPgClient::default());
        let router = PostgresRouter::new(
            unused_db.clone(),
            unused_db.clone(),
            unused_db.clone(),
            unused_db.clone(),
        );
        let mut matcher = FeatureFlagMatcher::new(
            "sub_millisecond_user".to_string(),
            None,
            1,
            router,
            Arc::new(CohortCacheManager::new(unused_db.clone(), None, None)),
            empty_group_type_cache(),
            None,
        );
        let lookup = async {
            tokio::time::advance(Duration::from_micros(250)).await;
            HashKeyOverrideLookupResult::Found(HashMap::new())
        };

        matcher
            .evaluate_flags_with_overrides(
                crate::flags::flag_matching::FlagEvaluationOverrides::default(),
                lookup,
                Uuid::new_v4(),
                Vec::new(),
                HashSet::new(),
            )
            .await
            .unwrap();

        assert_eq!(
            db_prep_samples(&snapshotter),
            [(["postgres", "overrides", "success"].map(String::from), 0.25)]
        );
    }

    const PARALLEL_LOOKUP_EMAIL: &str = "parallel@example.com";
    const STORED_HASH_KEY: &str = "stored_hash_key";

    #[derive(Clone, Copy, Debug)]
    enum DbPropertyKind {
        Person,
        StaticCohort,
        Group,
    }

    /// A ten-variant flag, so a different hash key almost always picks a different variant.
    fn multivariate_continuity_flag(team_id: TeamId, id: i32, key: &str) -> FeatureFlag {
        let variants = (0..10)
            .map(|i| MultivariateFlagVariant {
                key: format!("variant_{i}"),
                rollout_percentage: 10.0,
                ..Default::default()
            })
            .collect();
        mock!(FeatureFlag,
            id: id,
            team_id: team_id,
            key: key.mock_into(),
            ensure_experience_continuity: Some(true),
            filters: FlagFilters {
                multivariate: Some(MultivariateFlagOptions {
                    variants,
                    ..Default::default()
                }),
                ..mock!(FlagFilters)
            }
        )
    }

    fn person_email_filter() -> PropertyFilter {
        mock!(PropertyFilter,
            key: "email".mock_into(),
            value: Some(json!(PARALLEL_LOOKUP_EMAIL)),
            prop_type: PropertyType::Person
        )
    }

    fn continuity_property_flag(team_id: TeamId) -> FeatureFlag {
        mock!(FeatureFlag,
            id: 3,
            team_id: team_id,
            key: "continuity_property_flag".mock_into(),
            ensure_experience_continuity: Some(true),
            filters: person_email_filter().mock_into()
        )
    }

    fn flag_outcome(response: &FlagsResponse, key: &str) -> Option<(bool, bool, String)> {
        response
            .flags
            .get(key)
            .map(|flag| (flag.enabled, flag.failed, flag.reason.code.clone()))
    }

    fn db_prep_samples(snapshotter: &Snapshotter) -> Vec<([String; 3], f64)> {
        snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .filter(|(key, ..)| key.key().name() == FLAG_DB_PREP_DURATION_MS)
            .flat_map(|(key, _, _, value)| {
                let label = |name: &str| {
                    key.key()
                        .labels()
                        .find(|label| label.key() == name)
                        .map(|label| label.value().to_string())
                        .unwrap()
                };
                let labels = ["source", "needs", "outcome"].map(label);
                let DebugValue::Histogram(durations) = value else {
                    panic!("{FLAG_DB_PREP_DURATION_MS} must be a histogram, got {value:?}");
                };
                durations
                    .into_iter()
                    .map(move |duration| (labels.clone(), duration.into_inner()))
            })
            .collect()
    }

    fn db_prep_labels(snapshotter: &Snapshotter) -> Vec<[String; 3]> {
        db_prep_samples(snapshotter)
            .into_iter()
            .map(|(labels, _)| labels)
            .collect()
    }

    /// Inserts the person, plus the cohort membership or group row that `kind` reads, and
    /// returns a flag that matches only when the properties fetch reads those rows.
    async fn insert_person_and_db_property_flag(
        context: &TestContext,
        team_id: TeamId,
        distinct_id: &str,
        kind: Option<DbPropertyKind>,
    ) -> Option<FeatureFlag> {
        let person_id = context
            .insert_person(
                team_id,
                distinct_id.to_string(),
                Some(json!({"email": PARALLEL_LOOKUP_EMAIL})),
            )
            .await
            .unwrap();
        let filter = match kind? {
            DbPropertyKind::Person => person_email_filter(),
            DbPropertyKind::StaticCohort => {
                let cohort = context
                    .insert_cohort(team_id, Some("Static".to_string()), json!({}), true)
                    .await
                    .unwrap();
                context
                    .add_person_to_cohort(cohort.id, person_id)
                    .await
                    .unwrap();
                mock!(PropertyFilter,
                    key: "id".mock_into(),
                    value: Some(json!(cohort.id)),
                    operator: Some(OperatorType::In),
                    prop_type: PropertyType::Cohort
                )
            }
            DbPropertyKind::Group => {
                context
                    .create_group(
                        team_id,
                        "organization",
                        "acme",
                        json!({"tier": "enterprise"}),
                    )
                    .await
                    .unwrap();
                organization_tier_filter(OperatorType::Exact)
            }
        };
        Some(mock!(FeatureFlag,
            id: 2,
            team_id: team_id,
            key: "property_flag".mock_into(),
            filters: filter.mock_into()
        ))
    }

    fn matcher_with_real_caches(
        context: &TestContext,
        team_id: TeamId,
        distinct_id: &str,
        router: PostgresRouter,
    ) -> FeatureFlagMatcher {
        FeatureFlagMatcher::new(
            distinct_id.to_string(),
            None,
            team_id,
            router,
            Arc::new(CohortCacheManager::new(
                context.non_persons_reader.clone(),
                None,
                None,
            )),
            Arc::new(GroupTypeCacheManager::new(
                context.persons_reader.clone(),
                None,
                None,
            )),
            Some(HashMap::from([("organization".to_string(), json!("acme"))])),
        )
    }

    /// The properties fetch gets the whole persons DB deadline, not what a slower override lookup
    /// leaves of it. A lookup that outlasts the deadline fails only the continuity flag.
    #[tokio::test]
    async fn test_slow_override_lookup_does_not_consume_property_fetch_deadline() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "slow_lookup_user";
        let property_flag = insert_person_and_db_property_flag(
            &context,
            team.id,
            distinct_id,
            Some(DbPropertyKind::Person),
        )
        .await
        .unwrap();
        let deadline = Duration::from_millis(1000);
        let mut matcher = matcher_with_real_caches(
            &context,
            team.id,
            distinct_id,
            context.create_postgres_router(),
        )
        .with_persons_db_deadline(Some(tokio::time::Instant::now() + deadline));
        let flags = flag_list_with_metadata(vec![property_flag]);
        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let slow_lookup = async {
            tokio::time::sleep(deadline + Duration::from_millis(100)).await;
            HashKeyOverrideLookupResult::Failed
        };
        let response = matcher
            .evaluate_flags_with_overrides(
                crate::flags::flag_matching::FlagEvaluationOverrides::default(),
                slow_lookup,
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        assert_eq!(
            flag_outcome(&response, "property_flag"),
            Some((true, false, "condition_match".to_string()))
        );
    }

    /// When a request needs both the hash key override lookup and the properties fetch, the
    /// continuity flag hashes on the override and the property flag matches on DB properties.
    /// The canonical log fields come from both paths, so a lookup moved onto another task, which
    /// does not inherit the canonical log scope, would drop them.
    #[rstest::rstest]
    #[case::person_with_stored_override(Some(DbPropertyKind::Person), true, None, "both")]
    #[case::static_cohort_with_stored_override(
        Some(DbPropertyKind::StaticCohort),
        true,
        None,
        "both"
    )]
    #[case::group_with_stored_override(Some(DbPropertyKind::Group), true, None, "both")]
    #[case::person_with_written_override(
        Some(DbPropertyKind::Person),
        true,
        Some("anon_id"),
        "both"
    )]
    #[case::group_with_written_override(Some(DbPropertyKind::Group), true, Some("anon_id"), "both")]
    #[case::continuity_only(None, true, None, "overrides")]
    #[case::property_only(Some(DbPropertyKind::Person), false, None, "evaluation")]
    #[tokio::test]
    async fn test_override_lookup_and_property_fetch_results_combine(
        #[case] property_kind: Option<DbPropertyKind>,
        #[case] with_continuity_flag: bool,
        #[case] anon_distinct_id: Option<&str>,
        #[case] expected_db_prep_needs: &str,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "parallel_user";
        let property_flag =
            insert_person_and_db_property_flag(&context, team.id, distinct_id, property_kind).await;
        let continuity_flag = multivariate_continuity_flag(team.id, 1, "continuity_flag");
        if with_continuity_flag {
            context
                .insert_flag(team.id, Some(continuity_flag.clone().mock_into()))
                .await
                .unwrap();
        }
        if anon_distinct_id.is_none() && with_continuity_flag {
            set_feature_flag_hash_key_overrides(
                &context.create_postgres_router(),
                team.id,
                vec![distinct_id.to_string()],
                STORED_HASH_KEY.to_string(),
            )
            .await
            .unwrap();
        }
        let expected_hash_key = anon_distinct_id.unwrap_or(STORED_HASH_KEY);
        let mut matcher = matcher_with_real_caches(
            &context,
            team.id,
            distinct_id,
            context.create_postgres_router(),
        );
        let expected_variant = matcher
            .get_match(
                &continuity_flag,
                None,
                None,
                Some(&HashMap::from([(
                    continuity_flag.key.clone(),
                    expected_hash_key.to_string(),
                )])),
                &None,
            )
            .unwrap()
            .variant;
        if with_continuity_flag {
            let variant_without_override = matcher
                .get_match(&continuity_flag, None, None, None, &None)
                .unwrap()
                .variant;
            assert_ne!(
                expected_variant, variant_without_override,
                "precondition: the override must pick a different variant than the distinct_id"
            );
        }
        let flags: Vec<FeatureFlag> = with_continuity_flag
            .then(|| continuity_flag.clone())
            .into_iter()
            .chain(property_flag.clone())
            .collect();

        let (response, log) = run_with_canonical_log(
            FlagsCanonicalLogLine::new(Uuid::new_v4(), "127.0.0.1".to_string()),
            matcher.evaluate_all_feature_flags(
                flag_list_with_metadata(flags),
                None,
                None,
                anon_distinct_id.map(str::to_string),
                Uuid::new_v4(),
                None,
                false,
            ),
        )
        .await;
        let response = response.unwrap();

        assert!(!response.errors_while_computing_flags);
        assert_eq!(
            response
                .flags
                .get("continuity_flag")
                .map(|flag| flag.variant.clone()),
            with_continuity_flag.then_some(expected_variant)
        );
        assert_eq!(
            response
                .flags
                .get("property_flag")
                .map(|flag| (flag.enabled, flag.reason.code.as_str())),
            property_flag.as_ref().map(|_| (true, "condition_match"))
        );
        assert_eq!(
            log.hash_key_override_status,
            with_continuity_flag.then_some("found")
        );
        assert_eq!(
            log.db_property_fetches,
            usize::from(property_flag.is_some())
        );
        assert_eq!(
            db_prep_labels(&snapshotter),
            [["postgres", expected_db_prep_needs, "success"]]
        );
        if anon_distinct_id.is_some() {
            let stored = context
                .get_feature_flag_hash_key_overrides(team.id, vec![distinct_id.to_string()])
                .await
                .unwrap();
            assert_eq!(
                stored.get("continuity_flag").map(String::as_str),
                anon_distinct_id,
                "the override path must still write the request's anon_distinct_id"
            );
        }
    }

    /// A failed override lookup fails only the continuity flags. A continuity flag that also
    /// reads DB properties keeps the override error even though the properties fetch succeeded.
    /// The override check reads the non-persons pool and the properties fetch does not, so only
    /// the override lookup fails here.
    #[rstest::rstest]
    #[case::person(DbPropertyKind::Person)]
    #[case::static_cohort(DbPropertyKind::StaticCohort)]
    #[case::group(DbPropertyKind::Group)]
    #[tokio::test]
    async fn test_override_lookup_failure_errors_only_continuity_flags(
        #[case] property_kind: DbPropertyKind,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "parallel_user";
        let property_flag =
            insert_person_and_db_property_flag(&context, team.id, distinct_id, Some(property_kind))
                .await
                .unwrap();
        let continuity_flag = multivariate_continuity_flag(team.id, 1, "continuity_flag");
        let continuity_property_flag = continuity_property_flag(team.id);
        let rollout_flag =
            mock!(FeatureFlag, id: 4, team_id: team.id, key: "rollout_flag".mock_into());
        let failing_non_persons =
            Arc::new(CountingFailingClient::new(|| sqlx::Error::PoolTimedOut));
        let router = PostgresRouter::new(
            context.persons_reader.clone(),
            context.persons_writer.clone(),
            failing_non_persons.clone(),
            context.non_persons_writer.clone(),
        );
        let mut matcher = matcher_with_real_caches(&context, team.id, distinct_id, router);

        let response = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![
                    continuity_flag,
                    property_flag,
                    continuity_property_flag,
                    rollout_flag,
                ]),
                None,
                None,
                Some("anon_id".to_string()),
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(
            failing_non_persons.calls.load(Ordering::SeqCst) > 0,
            "precondition: the override check must reach the failing pool"
        );
        assert!(response.errors_while_computing_flags);
        let outcome = |key: &str| flag_outcome(&response, key);
        let failed_with = |code: &str| Some((false, true, code.to_string()));
        let matched = Some((true, false, "condition_match".to_string()));
        assert_eq!(
            outcome("continuity_flag"),
            failed_with("hash_key_override_error")
        );
        assert_eq!(
            outcome("continuity_property_flag"),
            failed_with("hash_key_override_error")
        );
        assert_eq!(outcome("property_flag"), matched);
        assert_eq!(outcome("rollout_flag"), matched);
        assert_eq!(
            db_prep_labels(&snapshotter),
            [["postgres", "both", "error"]]
        );
    }

    /// A failed properties fetch fails every flag that reads DB properties. The override lookup
    /// reads the same persons pool, so when a continuity flag is present it fails too. A flag
    /// that needs both reports the properties error, because DB preparation writes its errors
    /// after the override errors.
    #[rstest::rstest]
    #[case::with_continuity_flags(true, "both")]
    #[case::without_continuity_flags(false, "evaluation")]
    #[tokio::test]
    async fn test_property_fetch_failure_fails_db_property_flags(
        #[case] with_continuity_flags: bool,
        #[case] expected_db_prep_needs: &str,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "parallel_user";
        let property_flag = insert_person_and_db_property_flag(
            &context,
            team.id,
            distinct_id,
            Some(DbPropertyKind::Person),
        )
        .await
        .unwrap();
        let continuity_flag = multivariate_continuity_flag(team.id, 1, "continuity_flag");
        let continuity_property_flag = continuity_property_flag(team.id);
        let rollout_flag =
            mock!(FeatureFlag, id: 4, team_id: team.id, key: "rollout_flag".mock_into());
        let mut flags = vec![property_flag, rollout_flag];
        if with_continuity_flags {
            flags.extend([continuity_flag, continuity_property_flag]);
        }
        let router = PostgresRouter::new(
            setup_invalid_pg_client().await,
            context.persons_writer.clone(),
            context.non_persons_reader.clone(),
            context.non_persons_writer.clone(),
        );
        let mut matcher = matcher_with_real_caches(&context, team.id, distinct_id, router);

        let response = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(flags),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(response.errors_while_computing_flags);
        let outcome = |key: &str| flag_outcome(&response, key);
        let failed_with = |code: &str| Some((false, true, code.to_string()));
        assert_eq!(
            outcome("property_flag"),
            failed_with("timeout:pool_timeout")
        );
        assert_eq!(
            outcome("rollout_flag"),
            Some((true, false, "condition_match".to_string()))
        );
        assert_eq!(
            outcome("continuity_flag"),
            with_continuity_flags
                .then(|| failed_with("hash_key_override_error"))
                .flatten()
        );
        assert_eq!(
            outcome("continuity_property_flag"),
            with_continuity_flags
                .then(|| failed_with("timeout:pool_timeout"))
                .flatten()
        );
        assert_eq!(
            db_prep_labels(&snapshotter),
            [["postgres", expected_db_prep_needs, "error"]]
        );
    }

    /// The override lookup and the properties fetch both start before either finishes. The
    /// database never answers. When the two reads run one after the other, the second read starts
    /// after the deadline and does not ask for a connection, so the count stays at 1.
    #[rstest::rstest]
    #[case::override_read(None)]
    #[case::override_check(Some("anon_distinct_id"))]
    #[tokio::test(start_paused = true)]
    async fn test_override_lookup_and_property_fetch_start_together(
        #[case] anon_distinct_id: Option<&str>,
    ) {
        let stalled_db = Arc::new(StalledPgClient::default());
        let router = PostgresRouter::new(
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
            stalled_db.clone(),
        );
        let deadline = Duration::from_millis(500);
        let mut matcher = FeatureFlagMatcher::new(
            "stalled_user".to_string(),
            None,
            1,
            router,
            Arc::new(CohortCacheManager::new(stalled_db.clone(), None, None)),
            Arc::new(GroupTypeCacheManager::new(stalled_db.clone(), None, None)),
            None,
        )
        .with_persons_db_deadline(Some(tokio::time::Instant::now() + deadline));
        let mut flags = flag_list_with_metadata(vec![
            mock!(FeatureFlag,
                id: 1,
                key: "continuity_flag".mock_into(),
                ensure_experience_continuity: Some(true)
            ),
            mock!(FeatureFlag,
                id: 2,
                key: "person_flag".mock_into(),
                filters: person_email_filter().mock_into()
            ),
        ]);
        // Preloaded cohorts keep the cohort definitions lookup off the stalled pool.
        flags.cohorts = Some(Arc::from(Vec::new()));

        let start = tokio::time::Instant::now();
        let response = tokio::time::timeout(
            Duration::from_secs(60),
            matcher.evaluate_all_feature_flags(
                flags,
                None,
                None,
                anon_distinct_id.map(str::to_string),
                Uuid::new_v4(),
                None,
                false,
            ),
        )
        .await
        .expect("a stalled persons DB must not stall flag evaluation")
        .unwrap();
        let elapsed = start.elapsed();

        assert_eq!(
            response.flags["continuity_flag"].reason.code,
            "hash_key_override_error"
        );
        assert_eq!(
            response.flags["person_flag"].reason.code,
            "timeout:persons_db_deadline"
        );
        assert!(elapsed < deadline * 2, "took {elapsed:?}");
        assert_eq!(
            stalled_db.connection_requests.load(Ordering::SeqCst),
            2,
            "the override lookup and the properties fetch must both ask for a connection before the deadline"
        );
    }

    #[tokio::test]
    async fn test_hash_key_override_error_marks_continuity_flags_as_errors() {
        let context = TestContext::new(None).await;
        let router = context.create_postgres_router();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        let distinct_id = "user_distinct_id".to_string();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id,
            None, // device_id
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        // Create flags: one with experience continuity enabled, one without
        let flag_with_continuity = mock!(FeatureFlag,
            team_id: team.id,
            name: "Test Flag Continuity".mock_into(),
            key: "test-flag-continuity".mock_into(),
            ensure_experience_continuity: Some(true)
        );

        let flag_without_continuity = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            name: "Test Flag Normal".mock_into(),
            key: "test-flag-normal".mock_into()
        );

        let v2_flag_with_continuity: FeatureFlag = serde_json::from_value(json!({
            "id": 3, "team_id": team.id, "key": "test-flag-v2-continuity", "active": true,
            "ensure_experience_continuity": true,
            "filters": {"version": 2, "return_type": "boolean", "default_value": false, "rules": []}
        }))
        .unwrap();

        let flags = flag_list_with_metadata(vec![
            flag_with_continuity,
            flag_without_continuity,
            v2_flag_with_continuity,
        ]);

        // Build dependency graph for the flags
        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        // Test the scenario where hash key override reading fails
        // This simulates the case where we have experience continuity flags but hash override reads fail
        let overrides = crate::flags::flag_matching::FlagEvaluationOverrides {
            person_property_overrides: None,
            group_property_overrides: None,
            request_hash_key_override: None,
        };

        let response = matcher
            .evaluate_flags_with_overrides(
                overrides,
                std::future::ready(HashKeyOverrideLookupResult::Failed),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // Should have errors_while_computing_flags set to true
        assert!(
            response.errors_while_computing_flags,
            "Should have errors_while_computing_flags=true when hash override reads fail"
        );

        // The flag with experience continuity should have an error response
        let continuity_flag_response = response
            .flags
            .get("test-flag-continuity")
            .expect("Continuity flag should be present");
        assert!(
            !continuity_flag_response.enabled,
            "Flag with continuity should be disabled due to error"
        );
        assert_eq!(
            continuity_flag_response.reason.code, "hash_key_override_error",
            "Should have hash_key_override_error reason"
        );

        // The flag without experience continuity should NOT have an error (should be evaluated normally)
        let normal_flag_response = response.flags.get("test-flag-normal");
        // The normal flag might be evaluated normally, so we just check it's not affected by the hash override error
        if let Some(normal_response) = normal_flag_response {
            assert_ne!(
                normal_response.reason.code, "hash_key_override_error",
                "Normal flag should not have hash override error"
            );
        }

        let v2_response = &response.flags["test-flag-v2-continuity"];
        assert!(
            !v2_response.failed,
            "v2 flag with continuity should evaluate despite the hash override error"
        );
        assert_eq!(v2_response.reason.code, "no_condition_match");
    }

    #[tokio::test]
    async fn test_filtered_out_flag_with_experience_continuity_excluded_from_hash_key_error_response(
    ) {
        let context = TestContext::new(None).await;
        let router = context.create_postgres_router();
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        let distinct_id = "user_distinct_id".to_string();
        let mut matcher = FeatureFlagMatcher::new(
            distinct_id,
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        // A filtered-out flag with experience continuity should not trigger
        // hash-key-override error handling or appear in the response.
        let filtered_continuity_flag = mock!(FeatureFlag,
            team_id: team.id,
            name: "Filtered Continuity".mock_into(),
            key: "filtered-continuity".mock_into(),
            ensure_experience_continuity: Some(true)
        );

        let active_normal_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            name: "Active Normal".mock_into(),
            key: "active-normal".mock_into()
        );

        // Flag 1 is filtered out by runtime/tag filtering
        let filtered_out = std::collections::HashSet::from([1]);

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![filtered_continuity_flag, active_normal_flag]),
            filtered_out_flag_ids: filtered_out.clone(),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1, 2]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([(1, HashSet::new()), (2, HashSet::new())]),
                ..Default::default()
            }),
            cohorts: None,
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        // Simulate a hash-key-override read failure
        let overrides = crate::flags::flag_matching::FlagEvaluationOverrides {
            person_property_overrides: None,
            group_property_overrides: None,
            request_hash_key_override: None,
        };

        matcher.filtered_out_flag_ids = filtered_out;

        let response = matcher
            .evaluate_flags_with_overrides(
                overrides,
                std::future::ready(HashKeyOverrideLookupResult::Failed),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // The filtered-out continuity flag must not appear with a hash_key_override_error
        assert!(
            !response.flags.contains_key("filtered-continuity"),
            "Filtered-out flag should not appear in the response at all"
        );

        // The active non-continuity flag should be evaluated normally
        let active_response = response
            .flags
            .get("active-normal")
            .expect("Active flag should be present");
        assert_ne!(
            active_response.reason.code, "hash_key_override_error",
            "Active flag without continuity should not have hash override error"
        );
    }

    #[tokio::test]
    async fn test_flag_depending_on_disabled_flag_evaluates_to_false() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // Create a disabled base flag
        let base_flag: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "base_flag",
                "key": "base_flag",
                "active": false,
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Create a flag that depends on the disabled flag
        let dependent_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "dependent_flag".mock_into(),
            filters: dep_filter(1, // depends on flag id 1
            FlagValue::Boolean(true)).mock_into()
        );

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![base_flag, dependent_flag]),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1], vec![2]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([(1, HashSet::new()), (2, HashSet::from([1]))]),
                ..Default::default()
            }),
            ..Default::default()
        };

        // Build dependency graph for the flags
        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        // The base flag is user-disabled (active=false in DB), so it's in the filter set
        matcher.filtered_out_flag_ids = std::collections::HashSet::from([1]);

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // Disabled base flag should NOT be in the response (filtered out)
        assert!(
            !result.flags.contains_key("base_flag"),
            "Disabled flags should not be included in the response"
        );

        // Dependent flag should evaluate to false because its dependency is disabled
        // This confirms that dependency resolution works even though the disabled flag
        // is not in the response (it's evaluated internally)
        let dependent_result = result.flags.get("dependent_flag").unwrap();
        assert!(
            !dependent_result.enabled,
            "Flag depending on disabled flag should not be enabled"
        );
        assert_ne!(
            dependent_result.reason.code, "flag_disabled",
            "Dependent flag should not have flag_disabled reason (it's not disabled, its dependency is)"
        );
    }

    #[tokio::test]
    async fn test_filtered_out_flag_satisfies_evaluates_to_false_dependency() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // Flag A: active in DB, but will be filtered out by runtime/tags
        let flag_a: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "flag_a",
                "key": "flag_a",
                "active": true,
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Flag B depends on flag A with flag_evaluates_to=false.
        // Since A is filtered out (conceptually false), B's dependency should be satisfied.
        let flag_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_b".mock_into(),
            filters: dep_filter(1, // depends on flag id 1
            FlagValue::Boolean(false)).mock_into()
        );

        // Flag A is filtered out by runtime/tag filtering
        let filtered_out = std::collections::HashSet::from([1]);

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![flag_a, flag_b]),
            filtered_out_flag_ids: filtered_out.clone(),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1], vec![2]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([(1, HashSet::new()), (2, HashSet::from([1]))]),
                ..Default::default()
            }),
            cohorts: None,
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher.filtered_out_flag_ids = filtered_out;

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // Filtered-out flag A should not appear in the response
        assert!(
            !result.flags.contains_key("flag_a"),
            "Filtered-out flag should not appear in the response"
        );

        // Flag B should be enabled because its dependency (A evaluates to false) is satisfied
        let flag_b_result = result
            .flags
            .get("flag_b")
            .expect("Flag B should be in the response");
        assert!(
            flag_b_result.enabled,
            "Flag B should be enabled because filtered-out flag A is treated as false"
        );
    }

    #[tokio::test]
    async fn test_filtered_out_flag_fails_evaluates_to_true_dependency() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // Flag A: active in DB, but will be filtered out by runtime/tags
        let flag_a: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "flag_a",
                "key": "flag_a",
                "active": true,
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Flag B depends on flag A with flag_evaluates_to=true.
        // Since A is filtered out (pre-seeded as false), B's dependency should NOT be satisfied.
        let flag_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_b".mock_into(),
            filters: dep_filter(1, // depends on flag id 1
            FlagValue::Boolean(true)).mock_into()
        );

        // Flag A is filtered out by runtime/tag filtering
        let filtered_out = std::collections::HashSet::from([1]);

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![flag_a, flag_b]),
            filtered_out_flag_ids: filtered_out.clone(),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1], vec![2]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([(1, HashSet::new()), (2, HashSet::from([1]))]),
                ..Default::default()
            }),
            cohorts: None,
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher.filtered_out_flag_ids = filtered_out;

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // Filtered-out flag A should not appear in the response
        assert!(
            !result.flags.contains_key("flag_a"),
            "Filtered-out flag should not appear in the response"
        );

        // Flag B should be disabled because its dependency (A evaluates to true) is NOT satisfied
        let flag_b_result = result
            .flags
            .get("flag_b")
            .expect("Flag B should be in the response");
        assert!(
            !flag_b_result.enabled,
            "Flag B should be disabled because filtered-out flag A is treated as false, not true"
        );
    }

    #[tokio::test]
    async fn test_disabled_flags_not_dependencies_excluded_from_response() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // Create a disabled standalone flag (not a dependency of any active flag)
        let disabled_standalone: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 1,
                "team_id": team.id,
                "name": "disabled_standalone",
                "key": "disabled_standalone",
                "active": false,
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        // Create an active flag that doesn't depend on anything
        let active_flag: FeatureFlag = serde_json::from_value(json!(
            {
                "id": 2,
                "team_id": team.id,
                "name": "active_flag",
                "key": "active_flag",
                "active": true,
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100
                        }
                    ]
                }
            }
        ))
        .unwrap();

        let flags = flag_list_with_metadata(vec![disabled_standalone, active_flag]);

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        // The standalone flag is user-disabled (active=false in DB), so it's in the filter set
        matcher.filtered_out_flag_ids = std::collections::HashSet::from([1]);

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // Disabled standalone flag should NOT be in the response
        assert!(
            !result.flags.contains_key("disabled_standalone"),
            "Disabled standalone flags should be excluded from response"
        );

        // Active flag should be in the response
        let active_result = result.flags.get("active_flag").unwrap();
        assert!(active_result.enabled, "Active flag should be enabled");
    }

    #[tokio::test]
    async fn test_multi_level_dependency_with_filtered_out_intermediate() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));

        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // Three flags: C depends on B, B depends on A, and B is filtered out.
        // A is active and evaluates to true. B is filtered out (pre-seeded as false).
        // C depends on B with evaluates_to=false, so C should be enabled.
        let flag_a: FeatureFlag = serde_json::from_value(json!({
            "id": 1,
            "team_id": team.id,
            "name": "flag_a",
            "key": "flag_a",
            "active": true,
            "filters": {
                "groups": [{"properties": [], "rollout_percentage": 100}]
            }
        }))
        .unwrap();

        let flag_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_b".mock_into(),
            filters: dep_filter(1, // depends on A
            FlagValue::Boolean(true)).mock_into()
        );

        let flag_c = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            key: "flag_c".mock_into(),
            filters: dep_filter(2, FlagValue::Boolean(false)).mock_into() // depends on B, expects B to be false
        );

        // B is filtered out by runtime filtering
        let filtered_out = std::collections::HashSet::from([2]);

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![flag_a, flag_b, flag_c]),
            filtered_out_flag_ids: filtered_out.clone(),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1], vec![2], vec![3]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([
                    (1, HashSet::new()),
                    (2, HashSet::from([1])),
                    (3, HashSet::from([1, 2])),
                ]),
                ..Default::default()
            }),
            cohorts: None,
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );
        matcher.filtered_out_flag_ids = filtered_out;

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // A should be evaluated normally
        let flag_a_result = result.flags.get("flag_a").unwrap();
        assert!(flag_a_result.enabled, "Flag A should be enabled");

        // B is filtered out, should not appear
        assert!(
            !result.flags.contains_key("flag_b"),
            "Filtered-out flag B should not appear in the response"
        );

        // C depends on B (evaluates_to=false). B is pre-seeded as false, so C's dependency is satisfied.
        let flag_c_result = result.flags.get("flag_c").unwrap();
        assert!(
            flag_c_result.enabled,
            "Flag C should be enabled because filtered-out B is treated as false"
        );
    }

    // ======== Integration tests for experience continuity optimization ========

    #[tokio::test]
    async fn test_optimization_enabled_100_percent_rollout_evaluates_correctly() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "optimization_user_1".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "opt_user@example.com"})),
            )
            .await
            .unwrap();

        // Create a flag with 100% rollout and experience continuity enabled
        // This flag should NOT need a hash key override lookup
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "opt_100_percent".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup, properties: None)]
            ),
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            true, // optimization enabled
        )
        .await
        .unwrap();

        // Verify the optimization actually skipped the hash key override lookup
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 0,
            "100% rollout flag should skip hash key override lookup, but got {lookup_count} lookups"
        );

        // Flag should evaluate correctly even with optimization enabled
        assert!(
            result.flags.get("opt_100_percent").unwrap().enabled,
            "100% rollout flag should be enabled with optimization"
        );
        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[tokio::test]
    async fn test_optimization_enabled_partial_rollout_evaluates_correctly() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "optimization_user_2".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "opt_user2@example.com"})),
            )
            .await
            .unwrap();

        // Create a flag with 50% rollout and experience continuity enabled
        // This flag SHOULD need a hash key override lookup
        let flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "opt_partial_rollout".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup, properties: None, rollout_percentage: Some(50.0))]
            ),
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            true, // optimization enabled
        )
        .await
        .unwrap();

        // Verify the lookup DID happen for partial rollout (optimization doesn't skip it)
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 1,
            "Partial rollout flag should perform hash key override lookup, but got {lookup_count} lookups"
        );

        // Flag should evaluate (result depends on hash)
        assert!(
            result.flags.contains_key("opt_partial_rollout"),
            "Partial rollout flag should be evaluated with optimization"
        );
        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[tokio::test]
    async fn test_optimization_enabled_multivariate_evaluates_correctly() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "optimization_user_3".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "opt_user3@example.com"})),
            )
            .await
            .unwrap();

        // Create a multivariate flag with experience continuity
        // This flag SHOULD need a hash key override lookup
        let flag = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            key: "opt_multivariate".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: Some("Control".to_string()),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: Some("Test".to_string()),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            true, // optimization enabled
        )
        .await
        .unwrap();

        // Verify the lookup DID happen for multivariate (optimization doesn't skip it)
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 1,
            "Multivariate flag should perform hash key override lookup, but got {lookup_count} lookups"
        );

        // Flag should evaluate with a variant
        let flag_result = result.flags.get("opt_multivariate").unwrap();
        assert!(
            flag_result.enabled,
            "Multivariate flag should be enabled with optimization"
        );
        assert!(
            flag_result.variant.is_some(),
            "Multivariate flag should have a variant assigned"
        );
        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[tokio::test]
    async fn test_optimization_enabled_multivariate_with_100_percent_variant() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "optimization_user_4".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "opt_user4@example.com"})),
            )
            .await
            .unwrap();

        // Create a multivariate flag where one variant is at 100%
        // This flag should NOT need a hash key override lookup (optimization applies)
        let flag = mock!(FeatureFlag,
            id: 4,
            team_id: team.id,
            key: "opt_multivariate_100".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: Some("Control".to_string()),
                            rollout_percentage: 100.0, // 100% variant
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: Some("Test".to_string()),
                            rollout_percentage: 0.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            true, // optimization enabled
        )
        .await
        .unwrap();

        // Verify the optimization skipped the lookup (100% variant = no hashing needed)
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 0,
            "Multivariate flag with 100% variant should skip hash key override lookup, but got {lookup_count} lookups"
        );

        // Flag should evaluate with the 100% variant
        let flag_result = result.flags.get("opt_multivariate_100").unwrap();
        assert!(
            flag_result.enabled,
            "Flag with 100% variant should be enabled"
        );
        assert_eq!(
            flag_result.variant,
            Some("control".to_string()),
            "Should get the 100% variant"
        );
        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[tokio::test]
    async fn test_optimization_disabled_legacy_behavior() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "legacy_user".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "legacy@example.com"})),
            )
            .await
            .unwrap();

        // Create a flag with 100% rollout and experience continuity
        let flag = mock!(FeatureFlag,
            id: 5,
            team_id: team.id,
            key: "legacy_flag".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup, properties: None)]
            ),
            ensure_experience_continuity: Some(true)
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            false, // optimization disabled (legacy behavior)
        )
        .await
        .unwrap();

        // Flag should still evaluate correctly in legacy mode
        assert!(
            result.flags.get("legacy_flag").unwrap().enabled,
            "Flag should be enabled in legacy mode"
        );
        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[tokio::test]
    async fn test_optimization_mixed_flags() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "mixed_user".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "mixed@example.com"})),
            )
            .await
            .unwrap();

        // Flag 1: 100% rollout with continuity (can be optimized)
        let flag_optimizable = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_optimizable".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        // Flag 2: 50% rollout with continuity (needs lookup)
        let flag_needs_lookup = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_needs_lookup".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(50.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        // Flag 3: 100% rollout without continuity (no lookup needed)
        let flag_no_continuity = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            key: "flag_no_continuity".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let flags = flag_list_with_metadata(vec![
            flag_optimizable.clone(),
            flag_needs_lookup.clone(),
            flag_no_continuity.clone(),
        ]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            None,
            true, // optimization enabled
        )
        .await
        .unwrap();

        // Verify the lookup DID happen because flag_needs_lookup requires it.
        // Even though flag_optimizable could be optimized, the presence of
        // flag_needs_lookup forces a lookup for all flags with experience continuity.
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 1,
            "Mixed flags should perform lookup when at least one flag needs it, but got {lookup_count} lookups"
        );

        // All flags should be evaluated
        assert!(
            result.flags.contains_key("flag_optimizable"),
            "Optimizable flag should be evaluated"
        );
        assert!(
            result.flags.contains_key("flag_needs_lookup"),
            "Needs-lookup flag should be evaluated"
        );
        assert!(
            result.flags.contains_key("flag_no_continuity"),
            "No-continuity flag should be evaluated"
        );

        // 100% rollout flags should be enabled
        assert!(
            result.flags.get("flag_optimizable").unwrap().enabled,
            "100% rollout flag should be enabled"
        );
        assert!(
            result.flags.get("flag_no_continuity").unwrap().enabled,
            "100% rollout no-continuity flag should be enabled"
        );

        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    /// Tests that flag_keys filtering is applied before computing optimization stats.
    /// When only optimizable flags are requested via flag_keys, the lookup should be skipped
    /// even if other flags (not being evaluated) would require it.
    #[tokio::test]
    async fn test_optimization_respects_flag_keys_filter() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "flag_keys_user".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "flag_keys@example.com"})),
            )
            .await
            .unwrap();

        // Flag 1: 100% rollout with continuity (can be optimized)
        let flag_optimizable = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_optimizable".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        // Flag 2: 50% rollout with continuity (needs lookup)
        let flag_needs_lookup = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_needs_lookup".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(50.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            },
            ensure_experience_continuity: Some(true)
        );

        let flags =
            flag_list_with_metadata(vec![flag_optimizable.clone(), flag_needs_lookup.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            Some(vec!["flag_optimizable".to_string()]), // Only request the optimizable flag
            true,                                       // optimization enabled
        )
        .await
        .unwrap();

        // Verify the lookup was SKIPPED because we only requested flag_optimizable,
        // which is 100% rollout and doesn't need the hash key override lookup.
        // The flag_needs_lookup exists but wasn't requested, so it shouldn't trigger a lookup.
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 0,
            "Lookup should be skipped when flag_keys filters to only optimizable flags, but got {lookup_count} lookups"
        );

        // Only the requested flag should be evaluated
        assert!(
            result.flags.contains_key("flag_optimizable"),
            "Optimizable flag should be evaluated"
        );
        assert!(
            !result.flags.contains_key("flag_needs_lookup"),
            "Needs-lookup flag should NOT be evaluated when not in flag_keys"
        );

        // The optimizable flag should be enabled (100% rollout)
        assert!(
            result.flags.get("flag_optimizable").unwrap().enabled,
            "100% rollout flag should be enabled"
        );

        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    /// Tests that hash key lookup is NOT skipped when a requested flag depends on a flag that needs it.
    /// This ensures the optimization correctly considers transitive dependencies.
    ///
    /// Scenario:
    /// - Flag B: 50% rollout + experience continuity (needs hash lookup)
    /// - Flag A: 100% rollout + experience continuity, depends on Flag B (doesn't need lookup itself)
    /// - User requests only Flag A via flag_keys
    /// - The lookup should happen because Flag B (a dependency) requires it
    #[tokio::test]
    async fn test_optimization_considers_dependencies_for_flag_keys() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();
        let distinct_id = "dependency_user".to_string();

        context
            .insert_person(
                team.id,
                distinct_id.clone(),
                Some(json!({"email": "test@example.com"})),
            )
            .await
            .unwrap();

        // Flag B: 50% rollout with experience continuity (NEEDS hash lookup)
        // This is the dependency that requires the hash key override
        let flag_needs_lookup = mock!(FeatureFlag,
            team_id: team.id,
            key: "flag_needs_lookup".mock_into(),
            filters: mock!(FlagFilters,
                groups: vec![mock!(FlagPropertyGroup, properties: None, rollout_percentage: Some(50.0))]
            ),
            ensure_experience_continuity: Some(true)
        );

        // Flag A: Depends on Flag B, with 100% rollout and experience continuity.
        // This flag itself wouldn't need a hash lookup (100% rollout), but its dependency does.
        let flag_depends_on_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_depends_on_b".mock_into(),
            filters: dep_filter(1, FlagValue::Boolean(true)).mock_into(),
            ensure_experience_continuity: Some(true)
        );

        let flags =
            flag_list_with_metadata(vec![flag_needs_lookup.clone(), flag_depends_on_b.clone()]);

        // Reset counter before the test
        reset_hash_key_override_lookup_count();

        let router = context.create_postgres_router();
        let result = FeatureFlagMatcher::new(
            distinct_id.clone(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        )
        .evaluate_all_feature_flags(
            flags,
            None,
            None,
            Some("anon_distinct_id".to_string()),
            Uuid::new_v4(),
            Some(vec!["flag_depends_on_b".to_string()]), // Only request the dependent flag
            true,                                        // optimization enabled
        )
        .await
        .unwrap();

        // The lookup SHOULD happen because flag_needs_lookup (a dependency) requires it,
        // even though flag_depends_on_b itself wouldn't need it (100% rollout).
        // Before the fix, this would incorrectly be 0.
        let lookup_count = get_hash_key_override_lookup_count();
        assert_eq!(
            lookup_count, 1,
            "Hash key lookup should happen because dependency flag_needs_lookup requires it"
        );

        // The dependent flag should be evaluated
        assert!(
            result.flags.contains_key("flag_depends_on_b"),
            "Dependent flag should be evaluated"
        );

        // The dependency flag should also be in the result since it was evaluated as a dependency
        assert!(
            result.flags.contains_key("flag_needs_lookup"),
            "Dependency flag should also be evaluated"
        );

        assert!(
            !result.errors_while_computing_flags,
            "No errors should occur"
        );
    }

    #[rstest::rstest]
    #[case(json!("true"), true, FeatureFlagMatchReason::SuperConditionValue)]
    #[case(json!("false"), false, FeatureFlagMatchReason::SuperConditionValue)]
    #[case(json!(true), true, FeatureFlagMatchReason::SuperConditionValue)]
    #[case(json!(false), false, FeatureFlagMatchReason::SuperConditionValue)]
    #[tokio::test]
    async fn test_feature_enrollment_match_by_property_value(
        #[case] property_value: serde_json::Value,
        #[case] expected_match: bool,
        #[case] expected_reason: FeatureFlagMatchReason,
    ) {
        // The enrollment property key is derived as `$feature_enrollment/{flag_key}`.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            name: "Feature Enrollment Flag".mock_into(),
            key: "my-feature".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(0.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: Some(true),
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$feature_enrollment/my-feature": property_value})),
            )
            .await
            .unwrap();

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        assert_eq!(result.matches, expected_match);
        assert_eq!(result.reason, expected_reason);
    }

    #[tokio::test]
    async fn test_feature_enrollment_no_property_falls_through() {
        // Person without the enrollment property falls through to regular conditions.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            name: "Feature Enrollment Flag".mock_into(),
            key: "my-feature".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: None,
                    rollout_percentage: Some(0.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: Some(true),
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        context
            .insert_person(team.id, "not_enrolled_user".to_string(), None)
            .await
            .unwrap();

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "not_enrolled_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // Falls through to regular conditions (0% rollout → no match)
        assert!(!result.matches);
        assert_eq!(result.reason, FeatureFlagMatchReason::OutOfRolloutBound);
    }

    #[tokio::test]
    async fn test_paired_group_identifiers_avoid_cartesian_product() {
        use crate::utils::test_utils::create_group_in_pg;

        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Flag targeting "project" (group type index 0)
        let project_flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "name".to_string(),
                        value: Some(json!("Acme")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(0),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(0),
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Flag targeting "organization" (group type index 1)
        let org_flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            name: "org_flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "tier".to_string(),
                        value: Some(json!("enterprise")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,

                feature_enrollment: None,

                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        // Insert correct group rows
        create_group_in_pg(
            context.persons_reader.clone(),
            team.id,
            "project",
            "proj-456",
            json!({"name": "Acme"}),
        )
        .await
        .unwrap();

        create_group_in_pg(
            context.persons_reader.clone(),
            team.id,
            "organization",
            "org-123",
            json!({"tier": "enterprise"}),
        )
        .await
        .unwrap();

        // Insert a decoy row: project type (index 0) with org's key ("org-123").
        // With the old cartesian-product query this row would be fetched and its
        // properties would overwrite the correct project properties.
        create_group_in_pg(
            context.persons_reader.clone(),
            team.id,
            "project",
            "org-123",
            json!({"name": "DECOY"}),
        )
        .await
        .unwrap();

        let group_type_cache = mock_group_type_cache(
            [("project".to_string(), 0), ("organization".to_string(), 1)]
                .into_iter()
                .collect(),
        );

        let groups = HashMap::from([
            ("project".to_string(), json!("proj-456")),
            ("organization".to_string(), json!("org-123")),
        ]);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&project_flag, &org_flag])
            .await
            .unwrap();

        let group_props = matcher.flag_evaluation_state.get_group_properties();

        // Project (index 0) should have properties from (0, "proj-456"), not the decoy (0, "org-123")
        let project_props = group_props
            .get(&0)
            .expect("project group properties should be loaded");
        assert_eq!(
            project_props.get("name"),
            Some(&json!("Acme")),
            "Project properties should come from the correct (type_index, key) pair, not the cartesian-product decoy"
        );

        // Organization (index 1) should have its own properties
        let org_props = group_props
            .get(&1)
            .expect("organization group properties should be loaded");
        assert_eq!(org_props.get("tier"), Some(&json!("enterprise")));
    }

    #[tokio::test]
    async fn test_end_to_end_evaluation_via_precomputed_path() {
        // Exercises flag evaluation through the precomputed (EvaluationMetadata) path.
        // A(1)->B(2)->C(3) dependency chain where C has 100% rollout, B depends on C,
        // and A depends on B. All should evaluate to true.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // C: no deps, 100% rollout
        let flag_c = mock!(FeatureFlag,
            id: 3,
            team_id: team.id,
            key: "flag_c".mock_into()
        );

        // B: depends on C evaluating to true
        let flag_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_b".mock_into(),
            filters: dep_filter(3, FlagValue::Boolean(true)).mock_into()
        );

        // A: depends on B evaluating to true
        let flag_a = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "flag_a".mock_into(),
            filters: dep_filter(2, FlagValue::Boolean(true)).mock_into()
        );

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![flag_a, flag_b, flag_c]),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![3], vec![2], vec![1]],
                flags_with_missing_deps: vec![],
                transitive_deps: HashMap::from([
                    (1, HashSet::from([2, 3])),
                    (2, HashSet::from([3])),
                    (3, HashSet::new()),
                ]),
                ..Default::default()
            }),
            ..Default::default()
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // All three flags should evaluate to true via the dependency chain
        let flag_c_result = result
            .flags
            .get("flag_c")
            .expect("flag_c should be present");
        assert!(flag_c_result.enabled, "flag_c (no deps) should be enabled");

        let flag_b_result = result
            .flags
            .get("flag_b")
            .expect("flag_b should be present");
        assert!(
            flag_b_result.enabled,
            "flag_b (depends on flag_c=true) should be enabled"
        );

        let flag_a_result = result
            .flags
            .get("flag_a")
            .expect("flag_a should be present");
        assert!(
            flag_a_result.enabled,
            "flag_a (depends on flag_b=true) should be enabled"
        );
    }

    #[tokio::test]
    async fn test_precomputed_path_missing_dep_evaluates_to_false() {
        // Flag with a missing dependency should evaluate to false (fail closed)
        // when stages come from precomputed metadata.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context
            .insert_new_team(None)
            .await
            .expect("Failed to insert team in pg");

        // flag_a depends on a non-existent flag (id=999)
        let flag_a = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "flag_a".mock_into(),
            filters: dep_filter(999, FlagValue::Boolean(true)).mock_into()
        );

        // flag_b has no deps, 100% rollout
        let flag_b = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "flag_b".mock_into()
        );

        let flags = FeatureFlagList {
            flags: PreparedFlags::seal(vec![flag_a, flag_b]),
            evaluation_metadata: Arc::new(EvaluationMetadata {
                dependency_stages: vec![vec![1, 2]],
                flags_with_missing_deps: vec![1],
                transitive_deps: HashMap::from([(1, HashSet::new()), (2, HashSet::new())]),
                ..Default::default()
            }),
            ..Default::default()
        };

        let precomputed = PrecomputedDependencyGraph::build(&flags, None);

        assert!(precomputed.flags_with_missing_deps.contains(&1));

        let router = context.create_postgres_router();
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            router,
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let result = matcher
            .evaluate_flags_with_overrides(
                Default::default(),
                std::future::ready(HashKeyOverrideLookupResult::default()),
                Uuid::new_v4(),
                precomputed.evaluation_stages,
                precomputed.flags_with_missing_deps,
            )
            .await
            .unwrap();

        // flag_a has a missing dep and should evaluate to false (fail closed)
        let flag_a_result = result
            .flags
            .get("flag_a")
            .expect("flag_a should be present");
        assert!(
            !flag_a_result.enabled,
            "Flag with missing dependency should evaluate to false"
        );

        // flag_b should still evaluate normally
        let flag_b_result = result
            .flags
            .get("flag_b")
            .expect("flag_b should be present");
        assert!(flag_b_result.enabled, "flag_b (no deps) should be enabled");
    }

    #[tokio::test]
    async fn test_parallel_path_no_person_with_groups() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "industry".to_string(),
                        value: Some(json!("tech")),
                        operator: None,
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    ..Default::default()
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        context
            .create_group(
                team.id,
                "organization",
                "org_123",
                json!({"industry": "tech"}),
            )
            .await
            .unwrap();

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());
        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);

        // Use a distinct_id with no matching person in DB — exercises the parallel
        // path where person is None but group properties are fetched from DB.
        let mut matcher = FeatureFlagMatcher::new(
            "anonymous_user_no_person".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        let result = matcher
            .evaluate_all_feature_flags(
                flag_list_with_metadata(vec![flag.clone()]),
                None,
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        assert!(!result.errors_while_computing_flags);
        let flag_detail = result.flags.get("test_flag").unwrap();
        assert!(
            flag_detail.enabled,
            "Group flag should match from DB properties even without a person"
        );
    }

    // =========================================================================
    // Per-condition aggregation tests (mixed targeting: user + group in one flag)
    // =========================================================================

    #[tokio::test]
    async fn test_per_condition_aggregation_group_condition_uses_group_key_for_hashing() {
        // A flag with one group-aggregated condition. Verify that group property overrides
        // are correctly routed to the condition and that the condition matches when the
        // group properties satisfy the filter.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "industry".to_string(),
                        value: Some(json!("tech")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: Some(Some(1)),
                    extra: Default::default(),
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([("industry".to_string(), json!("tech"))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, None, Some(&group_overrides), None, &None)
            .unwrap();
        assert!(
            result.matches,
            "Group condition should match with correct group property"
        );
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
        assert_eq!(result.condition_index, Some(0));
    }

    #[tokio::test]
    async fn test_per_condition_aggregation_person_condition_uses_distinct_id_for_hashing() {
        // A flag with one person-aggregated condition (aggregation_group_type_index = None on
        // the condition). Verify the distinct_id is used for hashing.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "person-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("test@example.com")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: None, // Person-level condition
                    extra: Default::default(),
                }],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let result = matcher
            .get_match(&flag, Some(&person_overrides), None, None, &None)
            .unwrap();
        assert!(
            result.matches,
            "Person condition should match with correct person property"
        );
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_mixed_targeting_group_condition_fails_person_condition_matches() {
        // A flag with two conditions:
        //   Condition 0: group-aggregated (organization), requires industry=tech
        //   Condition 1: person-aggregated, requires email=test@example.com
        // The group type is NOT provided in the groups map, so condition 0 should fail gracefully
        // and condition 1 should still match.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: group-aggregated (organization)
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "industry".to_string(),
                            value: Some(json!("tech")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    // Condition 1: person-aggregated
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        // No groups provided — the group condition should be skipped
        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            None, // No groups!
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, Some(&person_overrides), None, None, &None)
            .unwrap();

        // The group condition (index 0) fails due to missing group type, but evaluation
        // continues and the person condition (index 1) matches.
        assert!(
            result.matches,
            "Person condition should match even though group condition was skipped"
        );
        assert_eq!(result.condition_index, Some(1));
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
    }

    /// Person condition variant for the reason-priority parametrized test below.
    /// Each variant produces a different non-matching reason from a single person condition,
    /// so the test can assert which reason wins when paired with a skipped group condition.
    #[derive(Debug, Clone, Copy)]
    enum PersonConditionVariant {
        /// Person condition with property filter that won't match — produces `NoConditionMatch`.
        FailsProperties,
        /// Person condition with 0% rollout — produces `OutOfRolloutBound`.
        FailsRollout,
        /// No person condition at all — only the group condition exists.
        Absent,
    }

    #[rstest::rstest]
    #[case::person_property_mismatch_outranks_skipped_group(
        PersonConditionVariant::FailsProperties,
        FeatureFlagMatchReason::NoConditionMatchGroupsNotEvaluated,
        Some(0)
    )]
    #[case::person_out_of_rollout_outranks_skipped_group(
        PersonConditionVariant::FailsRollout,
        FeatureFlagMatchReason::OutOfRolloutBound,
        Some(0)
    )]
    #[case::pure_group_flag_still_surfaces_no_group_type(
        PersonConditionVariant::Absent,
        FeatureFlagMatchReason::NoGroupType,
        Some(0)
    )]
    #[tokio::test]
    async fn test_mixed_targeting_reason_priority(
        #[case] person_variant: PersonConditionVariant,
        #[case] expected_reason: FeatureFlagMatchReason,
        #[case] expected_condition_index: Option<usize>,
    ) {
        // Regression coverage for the reason-priority ordering. When a person condition
        // produces a real evaluation result (NoConditionMatch or OutOfRolloutBound), it
        // should outrank a group condition that was skipped for missing context. When the
        // flag has no person condition, the skipped group condition should still surface
        // NoGroupType so callers know they're missing the group key.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let group_condition = FlagPropertyGroup {
            properties: Some(vec![PropertyFilter {
                key: "industry".to_string(),
                value: Some(json!("tech")),
                operator: Some(OperatorType::Exact),
                prop_type: PropertyType::Group,
                group_type_index: Some(1),
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }]),
            rollout_percentage: Some(100.0),
            variant: None,
            aggregation_group_type_index: Some(Some(1)),
            extra: Default::default(),
        };

        let groups = match person_variant {
            PersonConditionVariant::FailsProperties => vec![
                FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "email".to_string(),
                        value: Some(json!("test@example.com")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Person,
                        group_type_index: None,
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: None,
                    extra: Default::default(),
                },
                group_condition,
            ],
            PersonConditionVariant::FailsRollout => vec![
                FlagPropertyGroup {
                    // No property filters and 0% rollout — every distinct_id falls outside.
                    properties: None,
                    rollout_percentage: Some(0.0),
                    variant: None,
                    aggregation_group_type_index: None,
                    extra: Default::default(),
                },
                group_condition,
            ],
            PersonConditionVariant::Absent => vec![group_condition],
        };

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups,
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        // Person properties never match the FailsProperties variant, are irrelevant for
        // FailsRollout (no filter), and unused for Absent. No groups are ever provided.
        let person_overrides = HashMap::from([("email".to_string(), json!("other@example.com"))]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, Some(&person_overrides), None, None, &None)
            .unwrap();

        assert!(!result.matches);
        assert_eq!(result.reason, expected_reason);
        assert_eq!(result.condition_index, expected_condition_index);
    }

    fn organization_rollout_condition() -> FlagPropertyGroup {
        mock!(FlagPropertyGroup, aggregation_group_type_index: Some(Some(1)))
    }

    fn person_rollout_condition(rollout_percentage: f64) -> FlagPropertyGroup {
        mock!(FlagPropertyGroup, rollout_percentage: Some(rollout_percentage))
    }

    fn person_condition_with_organization_filter(operator: OperatorType) -> FlagPropertyGroup {
        mock!(FlagPropertyGroup, properties: Some(vec![organization_tier_filter(operator)]))
    }

    #[derive(Debug, Clone, Copy)]
    enum RequestGroupContext {
        GroupKey,
        UnusableGroupKey,
        PropertyOverrideOnly,
        Nothing,
    }

    /// Regression test: when the group type lookup fails, a flag whose answer depends on a
    /// group condition must fail, so client SDKs keep their cached value instead of reading
    /// `false`. Early exit is on, so a person condition outside its rollout must not settle the
    /// flag after an unknown one. A person match must not settle it after an unknown condition
    /// below 100% rollout, because that condition could stop on its rollout first.
    #[rstest::rstest]
    #[case::group_aggregation_fails_the_flag(
        vec![organization_rollout_condition()],
        RequestGroupContext::GroupKey,
        None
    )]
    #[case::group_filter_fails_the_flag(
        vec![person_condition_with_organization_filter(OperatorType::Exact)],
        RequestGroupContext::GroupKey,
        None
    )]
    #[case::group_property_override_fails_the_flag(
        vec![person_condition_with_organization_filter(OperatorType::IsNot)],
        RequestGroupContext::PropertyOverrideOnly,
        None
    )]
    #[case::no_groups_in_request_settles_false(
        vec![organization_rollout_condition()],
        RequestGroupContext::Nothing,
        Some((false, Some(0)))
    )]
    #[case::no_groups_in_request_matches_is_not(
        vec![person_condition_with_organization_filter(OperatorType::IsNot)],
        RequestGroupContext::Nothing,
        Some((true, Some(0)))
    )]
    #[case::unusable_group_key_matches_is_not(
        vec![person_condition_with_organization_filter(OperatorType::IsNot)],
        RequestGroupContext::UnusableGroupKey,
        Some((true, Some(0)))
    )]
    #[case::later_person_match_settles_true(
        vec![organization_rollout_condition(), person_rollout_condition(100.0)],
        RequestGroupContext::GroupKey,
        Some((true, Some(1)))
    )]
    #[case::later_person_miss_fails_the_flag(
        vec![organization_rollout_condition(), person_rollout_condition(0.0)],
        RequestGroupContext::GroupKey,
        None
    )]
    #[case::later_person_match_after_partial_rollout_fails_the_flag(
        vec![
            mock!(FlagPropertyGroup,
                properties: Some(vec![organization_tier_filter(OperatorType::Exact)]),
                rollout_percentage: Some(0.0)
            ),
            person_rollout_condition(100.0),
        ],
        RequestGroupContext::GroupKey,
        None
    )]
    #[tokio::test]
    async fn test_failed_group_type_lookup_fails_only_unsettled_flags(
        #[case] conditions: Vec<FlagPropertyGroup>,
        #[case] request_groups: RequestGroupContext,
        #[case] expected_match: Option<(bool, Option<usize>)>,
    ) {
        let organization_key = match request_groups {
            RequestGroupContext::GroupKey => Some(json!("acme")),
            RequestGroupContext::UnusableGroupKey => Some(json!("")),
            RequestGroupContext::PropertyOverrideOnly | RequestGroupContext::Nothing => None,
        };
        let (_context, mut matcher) =
            group_matcher_without_group_prep(organization_key.clone(), true).await;
        let group_property_overrides = match request_groups {
            RequestGroupContext::PropertyOverrideOnly => Some(HashMap::from([(
                "organization".to_string(),
                HashMap::from([("tier".to_string(), json!("enterprise"))]),
            )])),
            RequestGroupContext::UnusableGroupKey => {
                crate::handler::properties::get_group_property_overrides(
                    organization_key.map(|key| HashMap::from([("organization".to_string(), key)])),
                    None,
                )
            }
            RequestGroupContext::GroupKey | RequestGroupContext::Nothing => None,
        };
        matcher.set_group_type_mapping_failed_for_test(FlagError::DatabaseUnavailable);
        let flag = mock!(FeatureFlag,
            filters: FlagFilters {
                groups: conditions,
                early_exit: Some(true),
                ..Default::default()
            }
        );

        let result = matcher.get_match(&flag, None, group_property_overrides.as_ref(), None, &None);

        match expected_match {
            Some(expected) => {
                let flag_match = result.unwrap();
                assert_eq!((flag_match.matches, flag_match.condition_index), expected);
            }
            None => assert_eq!(
                result.unwrap_err().evaluation_error_code(),
                "database_unavailable"
            ),
        }
    }

    #[tokio::test]
    async fn test_mixed_targeting_group_condition_matches_before_person_condition() {
        // When both conditions could match, the first one (group) wins because conditions
        // are evaluated in order.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: group-aggregated
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "industry".to_string(),
                            value: Some(json!("tech")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    // Condition 1: person-aggregated
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);
        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([("industry".to_string(), json!("tech"))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(
                &flag,
                Some(&person_overrides),
                Some(&group_overrides),
                None,
                &None,
            )
            .unwrap();

        // Condition 0 (group) matches first
        assert!(result.matches);
        assert_eq!(result.condition_index, Some(0));
    }

    #[tokio::test]
    async fn test_backwards_compat_flag_level_aggregation_used_when_condition_has_none() {
        // Flags saved before per-condition aggregation have aggregation_group_type_index only at
        // the flag level. The condition's effective_aggregation should fall back to the flag-level
        // value, preserving existing behavior.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "legacy-group-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "industry".to_string(),
                        value: Some(json!("tech")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: None, // No per-condition aggregation
                    extra: Default::default(),
                }],
                multivariate: None,
                aggregation_group_type_index: Some(1), // Flag-level aggregation
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([("industry".to_string(), json!("tech"))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, None, Some(&group_overrides), None, &None)
            .unwrap();

        // The flag-level aggregation_group_type_index=1 should be used as the fallback
        assert!(
            result.matches,
            "Flag-level aggregation should be used when condition has none"
        );
        assert_eq!(result.reason, FeatureFlagMatchReason::ConditionMatch);
    }

    #[tokio::test]
    async fn test_per_condition_aggregation_condition_level_takes_precedence_over_flag_level() {
        // When a condition has its own aggregation_group_type_index, it takes precedence over
        // the flag-level value. Here, the flag-level says person (None) but the condition
        // explicitly sets group type 1.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "override-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![PropertyFilter {
                        key: "industry".to_string(),
                        value: Some(json!("tech")),
                        operator: Some(OperatorType::Exact),
                        prop_type: PropertyType::Group,
                        group_type_index: Some(1),
                        negation: None,
                        compiled_regex: None,
                        extra: Default::default(),
                    }]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    // Condition explicitly sets group type 1, overriding the flag-level None
                    aggregation_group_type_index: Some(Some(1)),
                    extra: Default::default(),
                }],
                multivariate: None,
                aggregation_group_type_index: None, // Flag-level says person
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([("industry".to_string(), json!("tech"))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, None, Some(&group_overrides), None, &None)
            .unwrap();

        assert!(
            result.matches,
            "Condition-level aggregation (group) should take precedence over flag-level (person)"
        );
    }

    #[tokio::test]
    async fn test_mixed_targeting_variant_uses_condition_aggregation_for_hashing() {
        // Multivariate flag with two conditions using different aggregation. The variant
        // assignment should hash using the matching condition's aggregation mode.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "variant-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: group-aggregated — won't match (group not provided)
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "industry".to_string(),
                            value: Some(json!("tech")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    // Condition 1: person-aggregated — will match
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            key: "control".to_string(),
                            name: Some("Control".to_string()),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            key: "test".to_string(),
                            name: Some("Test".to_string()),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        // No groups provided, so the group condition is skipped.
        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // Person condition (index 1) matches, variant is assigned using distinct_id hash
        assert!(result.matches);
        assert_eq!(result.condition_index, Some(1));
        assert!(
            result.variant.is_some(),
            "Variant should be assigned using person aggregation"
        );
        let variant = result.variant.unwrap();
        assert!(
            variant == "control" || variant == "test",
            "Variant should be one of the defined variants, got: {variant}"
        );
    }

    #[tokio::test]
    async fn test_mixed_targeting_all_conditions_fail_returns_no_match() {
        // When no conditions match at all, the flag should return false with the highest
        // priority reason.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "no-match-flag".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: group-aggregated — no group provided
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "industry".to_string(),
                            value: Some(json!("tech")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    // Condition 1: person-aggregated — wrong email
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("wrong@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            None,
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, Some(&person_overrides), None, None, &None)
            .unwrap();

        assert!(!result.matches, "No conditions should match");
    }

    #[tokio::test]
    async fn test_mixed_targeting_rollout_only_conditions_with_different_aggregation() {
        // A flag with two rollout-only conditions (no property filters) with different
        // aggregation modes. Condition 0 is group-aggregated and should hash based on
        // the group key, condition 1 is person-aggregated and should hash based on
        // distinct_id. Both have 100% rollout, so condition 0 matches first.
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "rollout-mixed".mock_into(),
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: group-aggregated, 100% rollout, no properties
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    // Condition 1: person-aggregated, 100% rollout, no properties
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,

                feature_enrollment: None,
                holdout: None,
                early_exit: None,
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());

        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache,
            Some(groups),
        );

        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher.get_match(&flag, None, None, None, &None).unwrap();

        // Group condition (index 0) matches first since both are 100% rollout
        assert!(result.matches);
        assert_eq!(result.condition_index, Some(0));
    }

    /// Scenario 3: A single condition combines person and group property filters. The
    /// condition is group-aggregated (rollout hashes on the group key), but person filters
    /// act as an additional gate — only pro users within enterprise companies.
    #[rstest::rstest]
    #[case("pro", "enterprise", true, "both filters match")]
    #[case("free", "enterprise", false, "person filter fails")]
    #[case("pro", "startup", false, "group filter fails")]
    #[tokio::test]
    async fn test_mixed_targeting_single_condition_with_person_and_group_filters(
        #[case] plan: &str,
        #[case] company_size: &str,
        #[case] expected_match: bool,
        #[case] scenario: &str,
    ) {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-single-condition".mock_into(),
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![
                        mock!(PropertyFilter,
                            key: "plan".mock_into(),
                            value: Some(json!("pro")),
                            prop_type: PropertyType::Person
                        ),
                        mock!(PropertyFilter,
                            key: "size".mock_into(),
                            value: Some(json!("enterprise")),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(0)
                        ),
                    ]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: Some(Some(0)),
                    extra: Default::default(),
                }],
                ..Default::default()
            }
        );

        let group_type_cache =
            mock_group_type_cache([("company".to_string(), 0)].into_iter().collect());

        let groups = HashMap::from([("company".to_string(), json!("acme"))]);
        let person_overrides = HashMap::from([("plan".to_string(), json!(plan))]);
        let group_overrides = HashMap::from([(
            "company".to_string(),
            HashMap::from([("size".to_string(), json!(company_size))]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups),
        );
        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(
                &flag,
                Some(&person_overrides),
                Some(&group_overrides),
                None,
                &None,
            )
            .unwrap();
        assert_eq!(
            result.matches, expected_match,
            "Scenario '{scenario}': expected matches={expected_match}"
        );
    }

    /// Regression test: when a condition has an explicitly typed group filter for one index
    /// and an untyped filter that falls back to the condition's aggregation index, properties
    /// for the aggregation index must still be loaded.
    #[tokio::test]
    async fn test_mixed_typed_and_untyped_filters_loads_aggregation_properties() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Condition aggregates on group index 1 (project), has an explicitly typed
        // group filter for index 0 (company), plus an untyped filter that should
        // resolve against index 1 via the aggregation fallback.
        let flag = mock!(FeatureFlag,
            team_id: team.id,
            key: "mixed-typed-untyped".mock_into(),
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![
                        mock!(PropertyFilter,
                            key: "size".mock_into(),
                            value: Some(json!("enterprise")),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(0)
                        ),
                        // Untyped filter — resolve_for_filter falls back to aggregation index (1)
                        mock!(PropertyFilter,
                            key: "tier".mock_into(),
                            value: Some(json!("premium")),
                            prop_type: PropertyType::Group
                        ),
                    ]),
                    rollout_percentage: Some(100.0),
                    variant: None,
                    aggregation_group_type_index: Some(Some(1)),
                    extra: Default::default(),
                }],
                ..Default::default()
            }
        );

        let group_type_cache = mock_group_type_cache(
            [("company".to_string(), 0), ("project".to_string(), 1)]
                .into_iter()
                .collect(),
        );

        let groups = HashMap::from([
            ("company".to_string(), json!("acme")),
            ("project".to_string(), json!("proj-1")),
        ]);
        let group_overrides = HashMap::from([
            (
                "company".to_string(),
                HashMap::from([("size".to_string(), json!("enterprise"))]),
            ),
            (
                "project".to_string(),
                HashMap::from([("tier".to_string(), json!("premium"))]),
            ),
        ]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(groups),
        );
        matcher
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher
            .get_match(&flag, None, Some(&group_overrides), None, &None)
            .unwrap();

        assert!(
            result.matches,
            "Both filters should match: typed filter against index 0, untyped filter against aggregation index 1"
        );

        // Verify routing: when the aggregation index's data doesn't match,
        // the untyped filter should fail (proving it resolves against index 1, not index 0).
        let group_overrides_mismatch = HashMap::from([
            (
                "company".to_string(),
                HashMap::from([("size".to_string(), json!("enterprise"))]),
            ),
            (
                "project".to_string(),
                HashMap::from([("tier".to_string(), json!("basic"))]),
            ),
        ]);

        let mut matcher2 = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            group_type_cache.clone(),
            Some(HashMap::from([
                ("company".to_string(), json!("acme")),
                ("project".to_string(), json!("proj-1")),
            ])),
        );
        matcher2
            .prepare_flag_evaluation_state(&[&flag])
            .await
            .unwrap();

        let result = matcher2
            .get_match(&flag, None, Some(&group_overrides_mismatch), None, &None)
            .unwrap();

        assert!(
            !result.matches,
            "Untyped filter should fail when aggregation index data doesn't match"
        );
    }

    mod property_context_tests {
        use super::*;
        use crate::flags::flag_matching::PropertyContext;

        fn person_filter(key: &str) -> PropertyFilter {
            PropertyFilter {
                key: key.to_string(),
                value: Some(json!("v")),
                operator: Some(OperatorType::Exact),
                prop_type: PropertyType::Person,
                group_type_index: None,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }
        }

        fn group_filter(key: &str, gti: Option<i32>) -> PropertyFilter {
            PropertyFilter {
                key: key.to_string(),
                value: Some(json!("v")),
                operator: Some(OperatorType::Exact),
                prop_type: PropertyType::Group,
                group_type_index: gti,
                negation: None,
                compiled_regex: None,
                extra: Default::default(),
            }
        }

        #[test]
        fn test_person_filter_uses_person_properties() {
            let person_props = HashMap::from([("plan".into(), json!("pro"))]);
            let group_props = HashMap::new();
            let ctx = PropertyContext {
                person_properties: Some(&person_props),
                group_properties: &group_props,
                account_properties: &HashMap::new(),
                aggregation: None,
                request_has_group_context: false,
            };
            let result = ctx.resolve_for_filter(&person_filter("plan"));
            assert_eq!(result.get("plan"), Some(&json!("pro")));
        }

        #[test]
        fn test_person_filter_returns_empty_when_no_person_properties() {
            let group_props = HashMap::new();
            let ctx = PropertyContext {
                person_properties: None,
                group_properties: &group_props,
                account_properties: &HashMap::new(),
                aggregation: None,
                request_has_group_context: false,
            };
            let result = ctx.resolve_for_filter(&person_filter("plan"));
            assert!(result.is_empty());
        }

        #[test]
        fn test_group_filter_with_explicit_index() {
            let person_props = HashMap::new();
            let group_props = HashMap::from([(
                0,
                HashMap::from([("size".to_string(), json!("enterprise"))]),
            )]);
            let ctx = PropertyContext {
                person_properties: Some(&person_props),
                group_properties: &group_props,
                account_properties: &HashMap::new(),
                aggregation: Some(1),
                request_has_group_context: false,
            };
            // Explicit group_type_index takes precedence over aggregation
            let result = ctx.resolve_for_filter(&group_filter("size", Some(0)));
            assert_eq!(result.get("size"), Some(&json!("enterprise")));
        }

        #[test]
        fn test_group_filter_without_index_falls_back_to_aggregation() {
            let group_props =
                HashMap::from([(1, HashMap::from([("tier".to_string(), json!("premium"))]))]);
            let ctx = PropertyContext {
                person_properties: None,
                group_properties: &group_props,
                account_properties: &HashMap::new(),
                aggregation: Some(1),
                request_has_group_context: false,
            };
            let result = ctx.resolve_for_filter(&group_filter("tier", None));
            assert_eq!(result.get("tier"), Some(&json!("premium")));
        }

        #[test]
        fn test_group_filter_with_no_index_and_no_aggregation_returns_empty() {
            let group_props =
                HashMap::from([(0, HashMap::from([("size".to_string(), json!("big"))]))]);
            let ctx = PropertyContext {
                person_properties: None,
                group_properties: &group_props,
                account_properties: &HashMap::new(),
                aggregation: None,
                request_has_group_context: false,
            };
            let result = ctx.resolve_for_filter(&group_filter("size", None));
            assert!(result.is_empty());
        }

        #[test]
        fn test_account_filter_reads_only_the_account_map_of_the_aggregation() {
            let person_props = HashMap::from([("plan".to_string(), json!("person"))]);
            let group_props =
                HashMap::from([(1, HashMap::from([("plan".to_string(), json!("group"))]))]);
            let account_props =
                HashMap::from([(1, HashMap::from([("plan".to_string(), json!("account"))]))]);
            let ctx = PropertyContext {
                person_properties: Some(&person_props),
                group_properties: &group_props,
                account_properties: &account_props,
                aggregation: Some(1),
                request_has_group_context: true,
            };
            let filter = PropertyFilter {
                prop_type: PropertyType::AccountCustomProperty,
                ..person_filter("plan")
            };
            let result = ctx.resolve_for_filter(&filter);
            assert_eq!(result.get("plan"), Some(&json!("account")));
        }
    }

    #[tokio::test]
    async fn test_early_exit_behavior() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Create a flag with flag-level early_exit and two conditions:
        // 1. First condition: matches properties but has 0% rollout
        // 2. Second condition: would match all users with 100% rollout
        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-test-flag".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        // Should exit early at the first condition due to early_exit: true
        // Even though the second condition would match with 100% rollout
        let flag_result = result.flags.get("early-exit-test-flag").unwrap();
        assert!(!flag_result.enabled);
        assert_eq!(flag_result.reason.code, "out_of_rollout_bound");
        assert_eq!(flag_result.reason.condition_index, Some(0));
    }

    #[tokio::test]
    async fn test_early_exit_disabled_continues_evaluation() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Same setup but with flag-level early_exit disabled
        let flag = mock!(FeatureFlag,
            id: 2,
            team_id: team.id,
            key: "no-early-exit-test-flag".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(false),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None, // device_id
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get("no-early-exit-test-flag").unwrap();
        assert!(flag_result.enabled);
        assert_eq!(flag_result.reason.condition_index, Some(1));
    }

    /// early_exit only fires on the *matching* condition, not at index 0 unconditionally.
    /// Layout: condition 0 = no-match (wrong email), condition 1 = matches props + 0% rollout,
    /// condition 2 = 100% catch-all. early_exit must stop at index 1, never reaching index 2.
    #[tokio::test]
    async fn test_early_exit_non_first_position() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-non-first".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: property does not match — NoConditionMatch, no early exit
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("other@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    // Condition 1: property matches but 0% rollout — OutOfRolloutBound → early exit
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    // Condition 2: catch-all 100% — must never be reached
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get("early-exit-non-first").unwrap();
        assert!(!flag_result.enabled);
        assert_eq!(flag_result.reason.code, "out_of_rollout_bound");
        // Must stop at condition 1, not fall through to condition 2
        assert_eq!(flag_result.reason.condition_index, Some(1));
    }

    /// A condition where properties do NOT match produces NoConditionMatch, not
    /// OutOfRolloutBound. early_exit must not fire and evaluation must continue
    /// to the next condition. This guards against any future broadening of the
    /// early-exit guard beyond OutOfRolloutBound.
    #[tokio::test]
    async fn test_early_exit_no_condition_match_does_not_short_circuit() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-no-condition-match".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: property does not match — NoConditionMatch, must not early exit
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("other@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    // Condition 1: catch-all 100% — must be reached because condition 0 is NoConditionMatch
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        // Condition 0 is NoConditionMatch (wrong email), so early_exit must NOT fire.
        // Condition 1 is 100% with no property filter, so the flag must evaluate to true.
        let flag_result = result.flags.get("early-exit-no-condition-match").unwrap();
        assert!(flag_result.enabled);
        assert_eq!(flag_result.reason.condition_index, Some(1));
    }

    /// On a multivariate flag, early_exit returns false with no variant leak.
    /// The user matches condition properties but is excluded by 0% rollout.
    #[tokio::test]
    async fn test_early_exit_multivariate_no_variant_leak() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-multivariate".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: Some(MultivariateFlagOptions {
                    variants: vec![
                        MultivariateFlagVariant {
                            name: Some("Control".to_string()),
                            key: "control".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                        MultivariateFlagVariant {
                            name: Some("Test".to_string()),
                            key: "test".to_string(),
                            rollout_percentage: 50.0,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }),
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);
        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get("early-exit-multivariate").unwrap();
        assert!(!flag_result.enabled);
        assert_eq!(flag_result.reason.code, "out_of_rollout_bound");
        // No variant must be leaked when early_exit fires
        assert_eq!(flag_result.variant, None);
    }

    /// early_exit fires on a group-aggregated condition. The user matches the group
    /// property filter but is excluded by 0% rollout → OutOfRolloutBound early exit.
    #[tokio::test]
    async fn test_early_exit_group_aggregated_condition() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-group".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "industry".to_string(),
                            value: Some(json!("tech")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Group,
                            group_type_index: Some(1),
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: Some(Some(1)),
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: Some(1),
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let group_type_cache =
            mock_group_type_cache([("organization".to_string(), 1)].into_iter().collect());
        let groups = HashMap::from([("organization".to_string(), json!("org_123"))]);
        let group_overrides = HashMap::from([(
            "organization".to_string(),
            HashMap::from([
                ("industry".to_string(), json!("tech")),
                ("$group_key".to_string(), json!("org_123")),
            ]),
        )]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            group_type_cache,
            Some(groups),
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                None,
                Some(group_overrides),
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get("early-exit-group").unwrap();
        assert!(!flag_result.enabled);
        assert_eq!(flag_result.reason.code, "out_of_rollout_bound");
        assert_eq!(flag_result.reason.condition_index, Some(0));
    }

    /// Cohort-based conditions route through CohortCacheManager and return NoConditionMatch
    /// when the user is not in the cohort. early_exit must NOT fire on NoConditionMatch —
    /// evaluation must continue to the next condition. This guards against any future
    /// broadening of the early-exit guard that would incorrectly short-circuit cohort misses.
    #[tokio::test]
    async fn test_early_exit_cohort_no_condition_match_does_not_short_circuit() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Cohort requires $browser_version > 125; user has version 100 — NOT in cohort
        let cohort_row = context
            .insert_cohort(
                team.id,
                None,
                json!({
                    "properties": {
                        "type": "OR",
                        "values": [{
                            "type": "OR",
                            "values": [{
                                "key": "$browser_version",
                                "type": "person",
                                "value": "125",
                                "negation": false,
                                "operator": "gt"
                            }]
                        }]
                    }
                }),
                false,
            )
            .await
            .unwrap();

        context
            .insert_person(
                team.id,
                "test_user".to_string(),
                Some(json!({"$browser_version": 100})),
            )
            .await
            .unwrap();

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-cohort-no-match".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: NOT in cohort → NoConditionMatch, must NOT trigger early_exit
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "id".to_string(),
                            value: Some(json!(cohort_row.id)),
                            operator: Some(OperatorType::In),
                            prop_type: PropertyType::Cohort,
                            group_type_index: None,
                            negation: Some(false),
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                    // Condition 1: catch-all that MUST be reached since condition 0 is NoConditionMatch
                    FlagPropertyGroup {
                        properties: Some(vec![]),
                        rollout_percentage: Some(100.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache.clone(),
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(flags, None, None, None, Uuid::new_v4(), None, false)
            .await
            .unwrap();

        // Condition 0 is NoConditionMatch (user not in cohort), early_exit must NOT fire.
        // Condition 1 is a 100% catch-all, so the flag must evaluate to true.
        let flag_result = result.flags.get("early-exit-cohort-no-match").unwrap();
        assert!(flag_result.enabled);
        assert_eq!(flag_result.reason.condition_index, Some(1));
    }

    /// feature_enrollment (super condition) is evaluated before the regular condition loop,
    /// so it takes precedence over early_exit. A user whose enrollment property is set
    /// must get SuperConditionValue even when early_exit is enabled and condition 0 would
    /// otherwise trigger an early exit.
    #[tokio::test]
    async fn test_early_exit_feature_enrollment_takes_precedence() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        let flag_key = "early-exit-enrollment";

        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: flag_key.mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: would trigger early exit if the enrollment check didn't win first
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: Some(true),
                holdout: None,
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        // Set the enrollment property for the user — this is checked before any condition loop
        let enrollment_key = format!("$feature_enrollment/{flag_key}");
        let person_overrides = HashMap::from([
            ("email".to_string(), json!("test@example.com")),
            (enrollment_key, json!(true)),
        ]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get(flag_key).unwrap();
        // Enrollment check wins — flag is enabled with SuperConditionValue reason
        assert!(flag_result.enabled);
        assert_eq!(flag_result.reason.code, "super_condition_value");
    }

    /// Holdout is evaluated before the regular condition loop, so a user in holdout
    /// returns the holdout variant regardless of early_exit on the regular conditions.
    #[tokio::test]
    async fn test_early_exit_holdout_takes_precedence() {
        let context = TestContext::new(None).await;
        let cohort_cache = Arc::new(CohortCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        ));
        let team = context.insert_new_team(None).await.unwrap();

        // Use a distinct user key that hashes into the holdout exclusion window (< 100%).
        // We configure 100% exclusion so every user is in holdout.
        let flag = mock!(FeatureFlag,
            id: 1,
            team_id: team.id,
            key: "early-exit-holdout".mock_into(),
            active: true,
            filters: FlagFilters {
                non_v1: None,
                groups: vec![
                    // Condition 0: would trigger early exit if holdout didn't win first
                    FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: "email".to_string(),
                            value: Some(json!("test@example.com")),
                            operator: Some(OperatorType::Exact),
                            prop_type: PropertyType::Person,
                            group_type_index: None,
                            negation: None,
                            compiled_regex: None,
                            extra: Default::default(),
                        }]),
                        rollout_percentage: Some(0.0),
                        variant: None,
                        aggregation_group_type_index: None,
                        extra: Default::default(),
                    },
                ],
                multivariate: None,
                aggregation_group_type_index: None,
                payloads: None,
                feature_enrollment: None,
                holdout: Some(Holdout {
                    id: 42,
                    exclusion_percentage: 100.0,
                    ..Default::default()
                }),
                early_exit: Some(true),
                extra: Default::default(),
            }
        );

        let person_overrides = HashMap::from([("email".to_string(), json!("test@example.com"))]);

        let mut matcher = FeatureFlagMatcher::new(
            "test_user".to_string(),
            None,
            team.id,
            context.create_postgres_router(),
            cohort_cache,
            empty_group_type_cache(),
            None,
        );

        let flags = flag_list_with_metadata(vec![flag.clone()]);
        let result = matcher
            .evaluate_all_feature_flags(
                flags,
                Some(person_overrides),
                None,
                None,
                Uuid::new_v4(),
                None,
                false,
            )
            .await
            .unwrap();

        let flag_result = result.flags.get("early-exit-holdout").unwrap();
        // Holdout check wins — user is in holdout, variant is holdout-42
        assert!(flag_result.enabled);
        assert_eq!(flag_result.variant.as_deref(), Some("holdout-42"));
    }

    fn known_absent_person(keys: &[&str]) -> KnownAbsentProperties {
        KnownAbsentProperties {
            person: keys.iter().map(|key| key.to_string()).collect(),
            ..Default::default()
        }
    }

    fn known_absent_group(group_type: &str, keys: &[&str]) -> KnownAbsentProperties {
        KnownAbsentProperties {
            groups: HashMap::from([(
                group_type.to_string(),
                keys.iter().map(|key| key.to_string()).collect(),
            )]),
            ..Default::default()
        }
    }

    fn person_property_flag(
        id: i32,
        team_id: TeamId,
        key: &str,
        property: &str,
        operator: OperatorType,
    ) -> FeatureFlag {
        mock!(FeatureFlag,
            id: id,
            team_id: team_id,
            key: key.mock_into(),
            filters: mock!(PropertyFilter,
                key: property.mock_into(),
                operator: Some(operator)
            ).mock_into()
        )
    }

    fn v2_person_flag(team_id: TeamId, key: &str, predicates: serde_json::Value) -> FeatureFlag {
        mock!(FeatureFlag,
            team_id: team_id,
            key: key.mock_into(),
            filters: decode_filters(json!({
                "version": 2, "return_type": "boolean", "default_value": false,
                "rules": [{
                    "id": "00000000-0000-4000-8000-000000000001",
                    "rule_type": "targeted_release",
                    "targeting": {"properties": predicates},
                    "value": true,
                }],
            }))
            .unwrap()
        )
    }

    struct KnownAbsentSubject {
        context: TestContext,
        team_id: TeamId,
        distinct_id: String,
        person_overrides: Option<HashMap<String, serde_json::Value>>,
        groups: Option<HashMap<String, serde_json::Value>>,
        group_overrides: Option<HashMap<String, HashMap<String, serde_json::Value>>>,
    }

    impl KnownAbsentSubject {
        async fn new(person_properties: Option<serde_json::Value>) -> Self {
            let context = TestContext::new(None).await;
            let team = context.insert_new_team(None).await.unwrap();
            let distinct_id = Uuid::new_v4().to_string();
            context
                .insert_person(team.id, distinct_id.clone(), person_properties)
                .await
                .unwrap();
            Self {
                context,
                team_id: team.id,
                distinct_id,
                person_overrides: None,
                groups: None,
                group_overrides: None,
            }
        }

        async fn with_enterprise_org() -> Self {
            let mut subject = Self::new(None).await;
            let group_key = Uuid::new_v4().to_string();
            subject
                .context
                .create_group(
                    subject.team_id,
                    "organization",
                    &group_key,
                    json!({"tier": "enterprise"}),
                )
                .await
                .unwrap();
            subject.groups = Some(HashMap::from([(
                "organization".to_string(),
                json!(group_key),
            )]));
            subject.group_overrides = Some(HashMap::from([(
                "organization".to_string(),
                HashMap::from([("$group_key".to_string(), json!(group_key))]),
            )]));
            subject
        }

        async fn evaluate(
            &self,
            flags: Vec<FeatureFlag>,
            known_absent: KnownAbsentProperties,
        ) -> FlagsResponse {
            let cohort_cache = Arc::new(CohortCacheManager::new(
                self.context.non_persons_reader.clone(),
                None,
                None,
            ));
            let mut matcher = FeatureFlagMatcher::new(
                self.distinct_id.clone(),
                None,
                self.team_id,
                self.context.create_postgres_router(),
                cohort_cache,
                mock_group_type_cache(HashMap::from([
                    ("project".to_string(), 0),
                    ("organization".to_string(), 1),
                ])),
                self.groups.clone(),
            )
            .with_known_absent_properties(known_absent);
            matcher
                .evaluate_all_feature_flags(
                    flag_list_with_metadata(flags),
                    self.person_overrides.clone(),
                    self.group_overrides.clone(),
                    None,
                    Uuid::new_v4(),
                    None,
                    false,
                )
                .await
                .unwrap()
        }

        async fn evaluate_unlisted_and_listed(
            &self,
            flags: Vec<FeatureFlag>,
            listed: KnownAbsentProperties,
        ) -> (FlagsResponse, FlagsResponse) {
            let unlisted = self
                .evaluate(flags.clone(), KnownAbsentProperties::default())
                .await;
            reset_fetch_calls_count();
            let listed = self.evaluate(flags, listed).await;
            (unlisted, listed)
        }
    }

    #[rstest::rstest]
    #[case::db_skipped(false, 0)]
    #[case::db_fetched(true, 1)]
    #[tokio::test]
    async fn test_known_absent_person_property_hides_stored_value(
        #[case] force_fetch: bool,
        #[case] expected_fetches: u64,
    ) {
        let subject =
            KnownAbsentSubject::new(Some(json!({"plan": "pro", "email": "user@example.com"})))
                .await;
        let team_id = subject.team_id;
        let mut flags = vec![
            person_property_flag(1, team_id, "plan_is_set", "plan", OperatorType::IsSet),
            person_property_flag(
                2,
                team_id,
                "plan_is_not_set",
                "plan",
                OperatorType::IsNotSet,
            ),
        ];
        if force_fetch {
            flags.push(person_property_flag(
                3,
                team_id,
                "email_is_set",
                "email",
                OperatorType::IsSet,
            ));
        }

        reset_fetch_calls_count();
        let result = subject
            .evaluate(flags, known_absent_person(&["plan"]))
            .await;

        assert!(!result.errors_while_computing_flags);
        assert!(!result.flags["plan_is_set"].enabled);
        assert!(result.flags["plan_is_not_set"].enabled);
        assert_eq!(get_fetch_calls_count(), expected_fetches);
    }

    #[rstest::rstest]
    #[case::sent_value(vec![("plan", json!("pro"))], "plan")]
    #[case::sent_geoip_key(vec![("$geoip_city_name", json!("Sydney"))], "$geoip_city_name")]
    #[case::initial_os_copied_from_os(vec![("$os", json!("iOS"))], "$initial_os")]
    #[case::os_name_aliased_from_os(vec![("$os", json!("iOS"))], "$os_name")]
    #[case::injected_distinct_id(vec![], "distinct_id")]
    #[tokio::test]
    async fn test_known_absent_listing_wins_over_sent_and_synthesized_values(
        #[case] sent: Vec<(&str, serde_json::Value)>,
        #[case] listed_key: &str,
    ) {
        let mut subject = KnownAbsentSubject::new(None).await;
        subject.person_overrides = Some(
            sent.into_iter()
                .map(|(key, value)| (key.to_string(), value))
                .collect(),
        );
        let flag = person_property_flag(
            1,
            subject.team_id,
            "is_not_set_flag",
            listed_key,
            OperatorType::IsNotSet,
        );

        let (unlisted, listed) = subject
            .evaluate_unlisted_and_listed(vec![flag.clone()], known_absent_person(&[listed_key]))
            .await;

        assert!(
            !unlisted.flags[&flag.key].enabled,
            "without the listing, {listed_key} has a value"
        );
        assert!(!listed.errors_while_computing_flags);
        assert!(
            listed.flags[&flag.key].enabled,
            "a listed {listed_key} must read as absent"
        );
    }

    #[rstest::rstest]
    #[case::os_name_from_os("$os", "$os", "$os_name")]
    #[case::initial_os_from_os("$os", "$os", "$initial_os")]
    #[case::initial_browser_from_browser("$browser", "$browser", "$initial_browser")]
    #[case::initial_os_from_os_aliased_from_os_name("$os_name", "$os", "$initial_os")]
    #[tokio::test]
    async fn test_known_absent_source_key_does_not_feed_synthesized_values(
        #[case] stored_key: &str,
        #[case] listed_key: &str,
        #[case] filter_key: &str,
    ) {
        let subject = KnownAbsentSubject::new(Some(json!({ stored_key: "stored" }))).await;
        let flag = person_property_flag(
            1,
            subject.team_id,
            "is_not_set_flag",
            filter_key,
            OperatorType::IsNotSet,
        );

        let (unlisted, listed) = subject
            .evaluate_unlisted_and_listed(vec![flag.clone()], known_absent_person(&[listed_key]))
            .await;

        assert!(
            !unlisted.flags[&flag.key].enabled,
            "without the listing, {filter_key} is derived from the stored {stored_key}"
        );
        assert!(!listed.errors_while_computing_flags);
        assert!(
            listed.flags[&flag.key].enabled,
            "a listed {listed_key} must not feed {filter_key}"
        );
    }

    #[rstest::rstest]
    #[case::group_aggregated_stored_property(Some(1), "tier", None)]
    #[case::mixed_targeting_stored_property(None, "tier", Some(0))]
    #[case::group_aggregated_group_key(Some(1), "$group_key", None)]
    #[case::mixed_targeting_group_key(None, "$group_key", Some(0))]
    #[tokio::test]
    async fn test_known_absent_group_property_hides_stored_value(
        #[case] aggregation: Option<i32>,
        #[case] listed_key: &str,
        #[case] expected_fetches: Option<u64>,
    ) {
        let subject = KnownAbsentSubject::with_enterprise_org().await;
        let group_flag = |id: i32, key: &str, operator: OperatorType| {
            mock!(FeatureFlag,
                id: id,
                team_id: subject.team_id,
                key: key.mock_into(),
                filters: FlagFilters {
                    groups: vec![FlagPropertyGroup {
                        properties: Some(vec![PropertyFilter {
                            key: listed_key.to_string(),
                            ..organization_tier_filter(operator)
                        }]),
                        ..mock!(FlagPropertyGroup)
                    }],
                    aggregation_group_type_index: aggregation,
                    ..Default::default()
                }
            )
        };
        let flags = vec![
            group_flag(1, "is_set_flag", OperatorType::IsSet),
            group_flag(2, "is_not_set_flag", OperatorType::IsNotSet),
        ];

        let (unlisted, listed) = subject
            .evaluate_unlisted_and_listed(flags, known_absent_group("organization", &[listed_key]))
            .await;

        assert!(unlisted.flags["is_set_flag"].enabled);
        assert!(!unlisted.flags["is_not_set_flag"].enabled);
        assert!(!listed.errors_while_computing_flags);
        assert!(!listed.flags["is_set_flag"].enabled);
        assert!(listed.flags["is_not_set_flag"].enabled);
        if let Some(expected_fetches) = expected_fetches {
            assert_eq!(get_fetch_calls_count(), expected_fetches);
        }
    }

    #[rstest::rstest]
    #[case::other_group_type(known_absent_group("project", &["tier"]))]
    #[case::unknown_group_type(known_absent_group("no_such_type", &["tier"]))]
    #[case::person_key_of_same_name(known_absent_person(&["tier"]))]
    #[tokio::test]
    async fn test_known_absent_key_listed_for_another_source_keeps_stored_group_value(
        #[case] known_absent: KnownAbsentProperties,
    ) {
        let subject = KnownAbsentSubject::with_enterprise_org().await;
        let flag = mixed_targeting_flag(subject.team_id, OperatorType::Exact);

        let result = subject.evaluate(vec![flag.clone()], known_absent).await;

        assert!(!result.errors_while_computing_flags);
        assert!(result.flags[&flag.key].enabled);
    }

    #[rstest::rstest]
    #[case::raw_key("created_at")]
    #[case::sentinel_prefixed_key("__posthog_person_metadata__created_at")]
    #[tokio::test]
    async fn test_known_absent_never_hides_person_metadata_created_at(#[case] listed_key: &str) {
        let subject = KnownAbsentSubject::new(None).await;
        let flag = mock!(FeatureFlag,
            team_id: subject.team_id,
            filters: mock!(PropertyFilter,
                key: "created_at".mock_into(),
                value: Some(json!("2000-01-01")),
                operator: Some(OperatorType::IsDateAfter),
                prop_type: PropertyType::PersonMetadata
            ).mock_into()
        );
        let known_absent = FlagRequest {
            person_property_keys_known_absent: Some(json!([listed_key])),
            ..Default::default()
        }
        .known_absent_properties()
        .unwrap();

        reset_fetch_calls_count();
        let result = subject.evaluate(vec![flag.clone()], known_absent).await;

        assert_eq!(
            get_fetch_calls_count(),
            1,
            "the created_at column is only on the person row"
        );
        assert!(!result.errors_while_computing_flags);
        assert!(result.flags[&flag.key].enabled);
    }

    #[tokio::test]
    async fn test_known_absent_feature_enrollment_key_skips_db_and_falls_through() {
        let subject =
            KnownAbsentSubject::new(Some(json!({"$feature_enrollment/my-feature": true}))).await;
        let flag = mock!(FeatureFlag,
            team_id: subject.team_id,
            key: "my-feature".mock_into(),
            filters: FlagFilters {
                groups: vec![mock!(FlagPropertyGroup, rollout_percentage: Some(0.0))],
                feature_enrollment: Some(true),
                ..Default::default()
            }
        );

        let (unlisted, listed) = subject
            .evaluate_unlisted_and_listed(
                vec![flag.clone()],
                known_absent_person(&["$feature_enrollment/my-feature"]),
            )
            .await;

        assert!(unlisted.flags[&flag.key].enabled, "the person is enrolled");
        assert_eq!(get_fetch_calls_count(), 0);
        assert!(!listed.errors_while_computing_flags);
        assert!(
            !listed.flags[&flag.key].enabled,
            "without the enrollment the 0% rollout decides"
        );
    }

    enum PlanIsNotSetShape {
        DynamicCohortLeaf,
        FlagDependency,
        V2,
    }

    #[rstest::rstest]
    #[case::dynamic_cohort_leaf(PlanIsNotSetShape::DynamicCohortLeaf, None)]
    #[case::flag_dependency(PlanIsNotSetShape::FlagDependency, None)]
    #[case::v2_db_skipped(PlanIsNotSetShape::V2, Some(0))]
    #[tokio::test]
    async fn test_known_absent_key_reaches_plan_is_not_set_check(
        #[case] shape: PlanIsNotSetShape,
        #[case] expected_fetches: Option<u64>,
    ) {
        let subject = KnownAbsentSubject::new(Some(json!({"plan": "pro"}))).await;
        let team_id = subject.team_id;
        let (flags, asserted) = match shape {
            PlanIsNotSetShape::DynamicCohortLeaf => {
                let cohort = subject
                    .context
                    .insert_cohort(
                        team_id,
                        None,
                        json!({"properties": {"type": "OR", "values": [{"type": "OR", "values": [{
                            "key": "plan", "type": "person", "operator": "is_not_set",
                            "value": "is_not_set", "negation": false,
                        }]}]}}),
                        false,
                    )
                    .await
                    .unwrap();
                let flag = mock!(FeatureFlag,
                    team_id: team_id,
                    filters: mock!(PropertyFilter,
                        key: "id".mock_into(),
                        value: Some(json!(cohort.id)),
                        operator: Some(OperatorType::In),
                        prop_type: PropertyType::Cohort
                    ).mock_into()
                );
                (vec![flag.clone()], flag)
            }
            PlanIsNotSetShape::FlagDependency => {
                let leaf =
                    person_property_flag(23, team_id, "leaf_flag", "plan", OperatorType::IsNotSet);
                let parent = mock!(FeatureFlag,
                    id: 42,
                    team_id: team_id,
                    key: "parent_flag".mock_into(),
                    filters: dep_filter(leaf.id, FlagValue::Boolean(true)).mock_into()
                );
                (vec![leaf, parent.clone()], parent)
            }
            PlanIsNotSetShape::V2 => {
                let flag = v2_person_flag(
                    team_id,
                    "v2_plan_is_not_set",
                    json!([{"key": "plan", "type": "person", "operator": "is_not_set", "value": null}]),
                );
                (vec![flag.clone()], flag)
            }
        };

        let (unlisted, listed) = subject
            .evaluate_unlisted_and_listed(flags, known_absent_person(&["plan"]))
            .await;

        assert!(!unlisted.flags[&asserted.key].failed);
        assert!(
            !unlisted.flags[&asserted.key].enabled,
            "the stored plan is set"
        );
        assert!(!listed.errors_while_computing_flags);
        assert!(
            !listed.flags[&asserted.key].failed,
            "the listing must not fail the flag"
        );
        assert!(listed.flags[&asserted.key].enabled);
        if let Some(expected_fetches) = expected_fetches {
            assert_eq!(get_fetch_calls_count(), expected_fetches);
        }
    }

    /// `get_match` without preparation leaves the person state `Pending`, the one state in
    /// which a predicate key can be missing without being listed.
    #[rstest::rstest]
    #[case::no_key_missing_nothing_listed(vec![("plan", "pro"), ("email", "user@example.com")], &[], Some(false))]
    #[case::keys_missing_nothing_listed(vec![], &[], None)]
    #[case::every_missing_key_listed(vec![], &["plan", "email"], Some(true))]
    #[case::one_missing_key_unlisted(vec![], &["plan"], None)]
    #[tokio::test]
    async fn test_known_absent_v2_completeness_under_pending(
        #[case] sent: Vec<(&str, &str)>,
        #[case] listed: &[&str],
        #[case] expected_match: Option<bool>,
    ) {
        let (_context, matcher, team_id) = matcher_for_team("test_user").await;
        let matcher = matcher.with_known_absent_properties(known_absent_person(listed));
        let flag = v2_person_flag(
            team_id,
            "v2_neither_set",
            json!([
                {"key": "plan", "type": "person", "operator": "is_not_set", "value": null},
                {"key": "email", "type": "person", "operator": "is_not_set", "value": null},
            ]),
        );
        let overrides: HashMap<String, serde_json::Value> = sent
            .into_iter()
            .map(|(key, value)| (key.to_string(), json!(value)))
            .collect();
        assert!(matcher.flag_evaluation_state.person_properties_pending());

        let result = matcher.get_match(&flag, Some(&overrides), None, None, &None);

        assert_eq!(
            result.ok().map(|flag_match| flag_match.matches),
            expected_match
        );
    }

    #[rstest::rstest]
    #[case::listed(&["plan"], true)]
    #[case::unlisted(&[], false)]
    #[tokio::test]
    async fn test_known_absent_v1_completeness_under_pending(
        #[case] listed: &[&str],
        #[case] expected_match: bool,
    ) {
        let (_context, matcher, team_id) = matcher_for_team("test_user").await;
        let matcher = matcher.with_known_absent_properties(known_absent_person(listed));
        let flag = person_property_flag(
            1,
            team_id,
            "v1_plan_is_not_set",
            "plan",
            OperatorType::IsNotSet,
        );
        let overrides: HashMap<String, serde_json::Value> = HashMap::new();
        assert!(matcher.flag_evaluation_state.person_properties_pending());

        let result = matcher
            .get_match(&flag, Some(&overrides), None, None, &None)
            .unwrap();

        assert_eq!(result.matches, expected_match);
    }
}
