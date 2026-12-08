#[cfg(test)]
use crate::{
    api::{
        errors::FlagError,
        types::{
            Compression, FlagDetails, FlagDetailsMetadata, FlagEvaluationReason, FlagValue,
            FlagsQueryParams, FlagsResponse, LegacyFlagsResponse,
        },
    },
    cohorts::cohort_cache_manager::CohortCacheManager,
    cohorts::cohort_models::MembershipStampPolicy,
    cohorts::membership::{
        CohortMembershipError, CohortMembershipProvider, NoOpCohortMembershipProvider,
    },
    config::Config,
    flags::flag_group_type_mapping::GroupTypeCacheManager,
    flags::{
        flag_analytics::SURVEY_TARGETING_FLAG_PREFIX,
        flag_definitions_cache::FlagDefinitionsCache,
        flag_models::{
            EvaluationMetadata, FeatureFlag, FeatureFlagList, FlagFilters, FlagPropertyGroup,
            HypercacheFlagsWrapper,
        },
        flag_service::FlagService,
    },
    handler::{
        apply_minimal_flag_called_events,
        canonical_log::{run_with_canonical_log, FlagsCanonicalLogLine},
        decoding,
        evaluation::evaluate_feature_flags,
        flags::fetch_and_filter,
        properties, FeatureFlagEvaluationContext,
    },
    mock,
    properties::property_models::PropertyType,
    team::team_models::Team,
    utils::{
        mock::MockInto,
        test_utils::{
            flag_list_with_metadata_and_filter, insert_flags_for_team_in_redis,
            mock_group_type_cache, setup_hypercache_reader, setup_pg_reader_client,
            setup_pg_writer_client, setup_redis_client, setup_team_hypercache_reader,
            write_flags_wire_json_to_redis, TestContext,
        },
    },
};
use async_trait::async_trait;
use axum::http::HeaderMap;
use base64::{engine::general_purpose, Engine as _};
use bytes::Bytes;
use common_cache::NegativeCache;
use common_database::Client;
use common_geoip::GeoIpClient;
use reqwest::header::CONTENT_TYPE;
use rstest::rstest;
use serde_json::{json, Value};
use std::net::{Ipv4Addr, Ipv6Addr};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::{collections::HashMap, net::IpAddr, sync::Arc};
use uuid::Uuid;

#[derive(Debug, Default)]
struct CountingCohortMembershipProvider {
    call_count: AtomicUsize,
}

impl CountingCohortMembershipProvider {
    fn new() -> Self {
        Self {
            call_count: AtomicUsize::new(0),
        }
    }

    fn call_count(&self) -> usize {
        self.call_count.load(Ordering::Relaxed)
    }
}

#[async_trait]
impl CohortMembershipProvider for CountingCohortMembershipProvider {
    async fn check_memberships(
        &self,
        _team_id: common_types::TeamId,
        _person_uuid: Uuid,
        cohort_ids: &[crate::cohorts::cohort_models::CohortId],
    ) -> Result<HashMap<crate::cohorts::cohort_models::CohortId, bool>, CohortMembershipError> {
        self.call_count.fetch_add(1, Ordering::Relaxed);
        // Return false for all cohorts (like NoOpCohortMembershipProvider)
        Ok(cohort_ids.iter().map(|id| (*id, false)).collect())
    }
}

fn create_test_geoip_service() -> GeoIpClient {
    let config = Config::default_test_config();
    GeoIpClient::new(config.get_maxmind_db_path())
        .expect("Failed to create GeoIpService for testing")
}

enum GeoipExpected {
    /// GeoIP resolves and merges with the supplied person props (name + country keys).
    NameAndCountry,
    /// GeoIP is off, so only the supplied person prop survives.
    NameOnly,
    /// GeoIP resolves with no person props (country keys only).
    CountryOnly,
    /// Nothing to override.
    None,
}

#[rstest]
// GeoIP on, public IP, with person props → name preserved + geoip merged
#[case(
    false,
    true,
    IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)),
    GeoipExpected::NameAndCountry
)]
// GeoIP on, public IP, no person props → geoip only
#[case(
    false,
    false,
    IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)),
    GeoipExpected::CountryOnly
)]
// GeoIP off, public IP, with person props → only the person prop survives
#[case(
    true,
    true,
    IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)),
    GeoipExpected::NameOnly
)]
// GeoIP off, public IP, no person props → nothing
#[case(
    true,
    false,
    IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)),
    GeoipExpected::None
)]
// GeoIP on, loopback IP → GeoIP is on but resolves nothing
#[case(
    false,
    false,
    IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1)),
    GeoipExpected::None
)]
// GeoIP on, loopback IP, with person props → supplied props survive an unresolvable IP
#[case(
    false,
    true,
    IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1)),
    GeoipExpected::NameOnly
)]
fn test_geoip_person_property_overrides(
    #[case] geoip_disabled: bool,
    #[case] with_name: bool,
    #[case] ip: IpAddr,
    #[case] expected: GeoipExpected,
) {
    let geoip_service = create_test_geoip_service();
    let name = Value::String("John".to_string());

    let person_properties = with_name.then(|| HashMap::from([("name".to_string(), name.clone())]));

    let result = properties::get_person_property_overrides(
        geoip_disabled,
        person_properties,
        &ip,
        &geoip_service,
    );

    match expected {
        GeoipExpected::NameAndCountry => {
            let result = result.expect("expected property overrides");
            assert!(result.len() > 1);
            assert_eq!(result.get("name"), Some(&name));
            assert!(result.contains_key("$geoip_country_name"));
        }
        GeoipExpected::NameOnly => {
            let result = result.expect("expected property overrides");
            assert_eq!(result.len(), 1);
            assert_eq!(result.get("name"), Some(&name));
        }
        GeoipExpected::CountryOnly => {
            let result = result.expect("expected property overrides");
            assert!(!result.is_empty());
            assert!(result.contains_key("$geoip_country_name"));
        }
        GeoipExpected::None => assert!(result.is_none()),
    }
}

#[test]
// A supplied null survives only when the IP resolves nothing: the fill loop at
// properties.rs only visits keys MaxMind returns. That leftover null reads as
// "supplied" to `requires_db_property`, so it suppresses the person fetch; treat
// this as a presence test for the residual null, not a verdict that the DB
// suppression is correct.
fn test_supplied_geoip_null_survives_unresolvable_ip() {
    let geoip_service = create_test_geoip_service();
    let ip = IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1));
    let name = Value::String("John".to_string());

    let person_properties = HashMap::from([
        ("name".to_string(), name.clone()),
        ("$geoip_country_code".to_string(), Value::Null),
    ]);

    let result = properties::get_person_property_overrides(
        false,
        Some(person_properties),
        &ip,
        &geoip_service,
    );

    let result = result.expect("expected property overrides");
    assert_eq!(result.len(), 2);
    assert_eq!(result.get("name"), Some(&name));
    assert_eq!(result.get("$geoip_country_code"), Some(&Value::Null));
}

/// `supplied` is the value the request sends for `$geoip_country_code`, or `None` for a request
/// that sends person properties without that key at all (the `unrelated_key_only` case).
#[rstest]
#[case::differs(false, Some(Value::String("DE".to_string())), true, "DE")]
#[case::matches_lookup(false, Some(Value::String("US".to_string())), false, "US")]
#[case::null_counts_as_absent(false, Some(Value::Null), false, "US")]
#[case::unrelated_key_only(false, None, false, "US")]
#[case::geoip_disabled(true, Some(Value::String("DE".to_string())), false, "DE")]
#[tokio::test]
async fn test_canonical_log_records_geoip_divergence(
    #[case] geoip_disabled: bool,
    #[case] supplied: Option<Value>,
    #[case] expected_divergence: bool,
    #[case] expected_country: &str,
) {
    let geoip_service = create_test_geoip_service();
    let ip = IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8));

    // The `matches_lookup` case is only meaningful if the lookup really resolves this value.
    assert_eq!(
        geoip_service
            .get_geoip_properties(&ip.to_string())
            .unwrap_or_default()
            .get("$geoip_country_code")
            .map(String::as_str),
        Some("US")
    );

    let person_properties = supplied
        .map(|value| HashMap::from([("$geoip_country_code".to_string(), value)]))
        .or_else(|| {
            Some(HashMap::from([(
                "name".to_string(),
                Value::String("John".to_string()),
            )]))
        });

    let log = FlagsCanonicalLogLine::new(Uuid::new_v4(), ip.to_string());
    let (result, final_log) = run_with_canonical_log(log, async {
        properties::get_person_property_overrides(
            geoip_disabled,
            person_properties,
            &ip,
            &geoip_service,
        )
    })
    .await;

    assert_eq!(
        final_log.geoip_properties_differ_from_lookup,
        expected_divergence
    );

    // Supplied values win; the lookup only fills keys the request left absent or null.
    let result = result.expect("expected property overrides");
    assert_eq!(
        result.get("$geoip_country_code"),
        Some(&Value::String(expected_country.to_string()))
    );
    assert_eq!(
        result.contains_key("$geoip_country_name"),
        !geoip_disabled,
        "the lookup should fill the geoip keys the request didn't send, unless disabled"
    );
}

#[tokio::test]
async fn test_evaluate_feature_flags() {
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let writer: Arc<dyn Client + Send + Sync> = setup_pg_writer_client(None);
    let cohort_cache = Arc::new(CohortCacheManager::new(reader.clone(), None, None));
    let context = TestContext::new(None).await;
    let team = context
        .insert_new_team(None)
        .await
        .expect("Failed to insert team in pg");
    let flag = mock!(FeatureFlag,
        team_id: team.id,
        filters: mock!(crate::properties::property_models::PropertyFilter,
            key: "country".mock_into(),
            value: Some(json!("US"))
        ).mock_into()
    );

    let feature_flag_list = vec![flag].mock_into();

    let mut person_properties = HashMap::new();
    person_properties.insert("country".to_string(), json!("US"));

    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: "user123".to_string(),
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: reader.clone(),
        persons_writer: writer.clone(),
        non_persons_reader: reader.clone(),
        non_persons_writer: writer,
        cohort_cache: cohort_cache.clone(),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(reader.clone(), None, None)),
        person_property_overrides: Some(person_properties),
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();

    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();

    assert!(!result.errors_while_computing_flags);
    assert!(result.flags.contains_key("test_flag"));
    assert!(result.flags["test_flag"].enabled);
    let legacy_response = LegacyFlagsResponse::from_response(result);
    assert!(!legacy_response.errors_while_computing_flags);
    assert!(legacy_response.feature_flags.contains_key("test_flag"));
    assert_eq!(
        legacy_response.feature_flags["test_flag"],
        FlagValue::Boolean(true)
    );
}

#[tokio::test]
async fn test_evaluate_feature_flags_with_errors() {
    // Set up test dependencies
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

    context
        .insert_person(team.id, "user123".to_string(), None)
        .await
        .expect("Failed to insert person");

    // Create a feature flag with conditions that will cause an error
    let flag = mock!(FeatureFlag,
        key: "error-flag".mock_into(),
        name: "Error Flag".mock_into(),
        team_id: team.id,
        // Reference a non-existent cohort
        filters: mock!(crate::properties::property_models::PropertyFilter,
            key: "id".mock_into(),
            value: Some(json!(999999999)), // Very large cohort ID that doesn't exist
            operator: None,
            prop_type: PropertyType::Cohort
        ).mock_into()
    );

    let feature_flag_list = vec![flag].mock_into();

    // Set up evaluation context
    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: "user123".to_string(),
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: context.persons_reader.clone(),
        persons_writer: context.persons_writer.clone(),
        non_persons_reader: context.non_persons_reader.clone(),
        non_persons_writer: context.non_persons_writer.clone(),
        cohort_cache: cohort_cache.clone(),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        )),
        person_property_overrides: Some(HashMap::new()),
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();

    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();
    let error_flag = result.flags.get("error-flag");
    assert!(error_flag.is_some());
    assert_eq!(
        error_flag.unwrap(),
        &FlagDetails {
            key: "error-flag".to_string(),
            enabled: false,
            variant: None,
            failed: true,
            reason: FlagEvaluationReason {
                code: "dependency_not_found_cohort".to_string(),
                condition_index: None,
                description: Some("Cohort dependency not found".to_string()),
            },
            metadata: FlagDetailsMetadata {
                id: 1,
                version: 1,
                description: None,
                payload: None,
                has_experiment: false,
            },
            conditions: None,
            config_outcome: Default::default(),
        }
    );
    let legacy_response = LegacyFlagsResponse::from_response(result);
    assert!(legacy_response.errors_while_computing_flags);
}

#[test]
fn test_decode_request() {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/json".parse().unwrap());
    let body = Bytes::from(
        r#"{"token": "test_token", "distinct_id": "user123", "sent_at": "2023-11-14T22:13:20.000Z"}"#,
    );
    let meta = FlagsQueryParams::default();

    let result = decoding::decode_request(&headers, body, &meta);

    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));
    assert_eq!(
        request.sent_at.unwrap().timestamp_millis(),
        1_700_000_000_000
    );
}

#[test]
fn test_decode_request_unsupported_content_encoding() {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/json".parse().unwrap());
    let body = Bytes::from_static(b"{\"token\": \"test_token\", \"distinct_id\": \"user123\"}");
    let meta = FlagsQueryParams {
        compression: Some(Compression::Unsupported),
        ..Default::default()
    };

    let result = decoding::decode_request(&headers, body, &meta);
    assert!(matches!(result, Err(FlagError::RequestDecodingError(_))));
}

#[test]
fn test_decode_request_invalid_base64() {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/json".parse().unwrap());
    let body = Bytes::from_static(b"invalid_base64==");
    let meta = FlagsQueryParams {
        compression: Some(Compression::Base64),
        ..Default::default()
    };

    let result = decoding::decode_request(&headers, body, &meta);
    assert!(matches!(result, Err(FlagError::RequestDecodingError(_))));
}

#[test]
fn test_compression_as_str() {
    assert_eq!(Compression::Gzip.as_str(), "gzip");
    assert_eq!(Compression::Unsupported.as_str(), "unsupported");
}

#[test]
fn test_get_person_property_overrides_ipv4() {
    let geoip_service = create_test_geoip_service();
    let result = properties::get_person_property_overrides(
        false,
        Some(HashMap::new()),
        &IpAddr::V4(Ipv4Addr::new(8, 8, 8, 8)),
        &geoip_service,
    );
    assert!(result.is_some());
    let props = result.unwrap();
    assert!(props.contains_key("$geoip_country_name"));
}

#[test]
fn test_get_person_property_overrides_ipv6() {
    let geoip_service = create_test_geoip_service();
    let result = properties::get_person_property_overrides(
        false,
        Some(HashMap::new()),
        &IpAddr::V6(Ipv6Addr::new(0x2001, 0x4860, 0x4860, 0, 0, 0, 0, 0x8888)),
        &geoip_service,
    );
    assert!(result.is_some());
    let props = result.unwrap();
    assert!(props.contains_key("$geoip_country_name"));
}

#[test]
fn test_decode_request_unsupported_content_type() {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "text/plain".parse().unwrap());
    let body = Bytes::from_static(b"test");
    let meta = FlagsQueryParams::default();

    let result = decoding::decode_request(&headers, body, &meta);
    assert!(matches!(result, Err(FlagError::RequestDecodingError(_))));
}

#[test]
fn test_decode_request_malformed_json() {
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/json".parse().unwrap());
    let body = Bytes::from_static(b"{invalid json}");
    let meta = FlagsQueryParams::default();

    let result = decoding::decode_request(&headers, body, &meta);
    assert!(result.is_err(), "Expected an error, but got Ok");
}

#[test]
fn test_decode_request_form_urlencoded() {
    let mut headers = HeaderMap::new();
    headers.insert(
        CONTENT_TYPE,
        "application/x-www-form-urlencoded".parse().unwrap(),
    );
    let body =
        Bytes::from("data=eyJ0b2tlbiI6InRlc3RfdG9rZW4iLCJkaXN0aW5jdF9pZCI6InVzZXIxMjMifQ%3D%3D");
    let meta = FlagsQueryParams::default();

    let result = decoding::decode_request(&headers, body, &meta);
    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));
}

#[test]
fn test_decode_form_data_kludges() {
    // see https://github.com/PostHog/posthog/blob/master/posthog/utils.py#L686-L708
    // for the list of kludges we need to support
    let test_cases = vec![
        // No padding needed
        ("data=eyJ0b2tlbiI6InRlc3QifQ==", true),
        // Missing one padding character
        ("data=eyJ0b2tlbiI6InRlc3QifQ=", true),
        // Missing two padding characters
        ("data=eyJ0b2tlbiI6InRlc3QifQ", true),
        // With whitespace
        ("data=eyJ0b2tlbiI6I nRlc3QifQ==", true),
        // Missing data= prefix
        ("eyJ0b2tlbiI6InRlc3QifQ==", true),
    ];

    for (input, should_succeed) in test_cases {
        let body = Bytes::from(input);
        let result = decoding::decode_form_data(body, None, None);

        if should_succeed {
            assert!(result.is_ok(), "Failed to decode: {input}");
            let (request, _decoded) = result.unwrap();
            if input.contains("bio") {
                // Verify we can handle newlines in the decoded JSON
                let person_properties = request.person_properties.unwrap();
                assert_eq!(
                    person_properties.get("bio").unwrap().as_str().unwrap(),
                    "line1\nline2"
                );
            } else {
                assert_eq!(request.token, Some("test".to_string()));
            }
        } else {
            assert!(result.is_err(), "Expected error for input: {input}");
        }
    }
}

#[test]
fn test_handle_unencoded_form_data_with_emojis() {
    let json = json!({
        "token": "test_token",
        "distinct_id": "test_id",
        "person_properties": {
            "bio": "Hello 👋 World 🌍"
        }
    });

    let base64 = general_purpose::STANDARD.encode(json.to_string());
    let body = Bytes::from(format!("data={base64}"));

    let result = decoding::decode_form_data(body, None, None);
    assert!(result.is_ok(), "Failed to decode emoji content");

    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("test_id".to_string()));

    let person_properties = request.person_properties.unwrap();
    assert_eq!(
        person_properties.get("bio").unwrap(),
        &Value::String("Hello 👋 World 🌍".to_string())
    );
}

#[test]
fn test_decode_base64_encoded_form_data_with_emojis() {
    let json = json!({
        "token": "test_token",
        "distinct_id": "test_id",
        "person_properties": {
            "bio": "Hello 👋 World 🌍"
        }
    });

    let base64 = general_purpose::STANDARD.encode(json.to_string());
    let body = Bytes::from(format!("data={base64}"));

    let result = decoding::decode_form_data(body, Some(Compression::Base64), None);
    assert!(result.is_ok(), "Failed to decode emoji content");

    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("test_id".to_string()));

    let person_properties = request.person_properties.unwrap();
    assert_eq!(
        person_properties.get("bio").unwrap(),
        &Value::String("Hello 👋 World 🌍".to_string())
    );
}

#[test]
fn test_decode_form_data_compression_types() {
    let input = "data=eyJ0b2tlbiI6InRlc3QifQ==";
    let body = Bytes::from(input);

    // Base64 compression should work
    let result = decoding::decode_form_data(body.clone(), Some(Compression::Base64), None);
    assert!(result.is_ok());

    // No compression should work
    let result = decoding::decode_form_data(body.clone(), None, None);
    assert!(result.is_ok());

    // Gzip compression should fail
    let result = decoding::decode_form_data(body.clone(), Some(Compression::Gzip), None);
    assert!(matches!(
        result,
        Err(FlagError::RequestDecodingError(msg)) if msg.contains("not supported")
    ));

    // Unsupported compression should fail
    let result = decoding::decode_form_data(body, Some(Compression::Unsupported), None);
    assert!(matches!(
        result,
        Err(FlagError::RequestDecodingError(msg)) if msg.contains("Unsupported")
    ));
}

#[test]
fn test_decode_form_data_malformed_input() {
    let test_cases = vec![
        // Invalid base64
        "data=!@#$%",
        // Valid base64 but invalid JSON
        "data=eyd9", // encoded '{'
        // Empty input
        "data=",
    ];

    for input in test_cases {
        let body = Bytes::from(input);
        let result = decoding::decode_form_data(body, None, None);
        assert!(
            result.is_err(),
            "Expected error for malformed input: {input}",
        );
    }
}

#[test]
fn test_decode_form_data_real_world_payload() {
    let input = "data=eyJ0b2tlbiI6InNUTUZQc0ZoZFAxU3NnIiwiZGlzdGluY3RfaWQiOiIkcG9zdGhvZ19jb29raWVsZXNzIiwiZ3JvdXBzIjp7fSwicGVyc29uX3Byb3BlcnRpZXMiOnsiJGluaXRpYWxfcmVmZXJyZXIiOiIkZGlyZWN0IiwiJGluaXRpYWxfcmVmZXJyaW5nX2RvbWFpbiI6IiRkaXJlY3QiLCIkaW5pdGlhbF9jdXJyZW50X3VybCI6Imh0dHBzOi8vcG9zdGhvZy5jb20vIiwiJGluaXRpYWxfaG9zdCI6InBvc3Rob2cuY29tIiwiJGluaXRpYWxfcGF0aG5hbWUiOiIvIiwiJGluaXRpYWxfdXRtX3NvdXJjZSI6bnVsbCwiJGluaXRpYWxfdXRtX21lZGl1bSI6bnVsbCwiJGluaXRpYWxfdXRtX2NhbXBhaWduIjpudWxsLCIkaW5pdGlhbF91dG1fY29udGVudCI6bnVsbCwiJGluaXRpYWxfdXRtX3Rlcm0iOm51bGwsIiRpbml0aWFsX2dhZF9zb3VyY2UiOm51bGwsIiRpbml0aWFsX21jX2NpZCI6bnVsbCwiJGluaXRpYWxfZ2NsaWQiOm51bGwsIiRpbml0aWFsX2djbHNyYyI6bnVsbCwiJGluaXRpYWxfZGNsaWQiOm51bGwsIiRpbml0aWFsX2dicmFpZCI6bnVsbCwiJGluaXRpYWxfd2JyYWlkIjpudWxsLCIkaW5pdGlhbF9mYmNsaWQiOm51bGwsIiRpbml0aWFsX21zY2xraWQiOm51bGwsIiRpbml0aWFsX3R3Y2xpZCI6bnVsbCwiJGluaXRpYWxfbGlfZmF0X2lkIjpudWxsLCIkaW5pdGlhbF9pZ3NoaWQiOm51bGwsIiRpbml0aWFsX3R0Y2xpZCI6bnVsbCwiJGluaXRpYWxfcmR0X2NpZCI6bnVsbCwiJGluaXRpYWxfZXBpayI6bnVsbCwiJGluaXRpYWxfcWNsaWQiOm51bGwsIiRpbml0aWFsX3NjY2lkIjpudWxsLCIkaW5pdGlhbF9pcmNsaWQiOm51bGwsIiRpbml0aWFsX19reCI6bnVsbCwic3F1ZWFrRW1haWwiOiJsdWNhc0Bwb3N0aG9nLmNvbSIsInNxdWVha1VzZXJuYW1lIjoibHVjYXNAcG9zdGhvZy5jb20iLCJzcXVlYWtDcmVhdGVkQXQiOiIyMDI0LTEyLTE2VDE1OjU5OjAzLjQ1MVoiLCJzcXVlYWtQcm9maWxlSWQiOjMyMzg3LCJzcXVlYWtGaXJzdE5hbWUiOiJMdWNhcyIsInNxdWVha0xhc3ROYW1lIjoiRmFyaWEiLCJzcXVlYWtCaW9ncmFwaHkiOiJIb3cgZG8gcGVvcGxlIGRlc2NyaWJlIG1lOlxuXG4tIFNvbWV0aW1lcyBvYnNlc3NpdmVcbi0gT3Zlcmx5IG9wdGltaXN0aWNcbi0gTG9va3MgYXQgc2NyZWVucyBmb3Igd2F5IHRvbyBtYW55IGhvdXJzXG5cblllYWgsIEkgZ290IGFkZGljdGVkIHRvIGNvbXB1dGVycyBwcmV0dHkgeW91bmcgZHVlIHRvIFRpYmlhIGFuZCBSYWduYXJvayBPbmxpbmUg7aC97biFXG5cblRoYXQncyBhY3R1YWxseSBob3cgSSBsZWFybmVkIHRvIHNwZWFrIGVuZ2xpc2ghXG5cbkFueXdheSwgSSdtIEx1Y2FzLCBhIEJyYXppbGlhbiBlbmdpbmVlciB3aG8gbG92ZXMgY29kaW5nLCBhbmltYWxzLCBib29rcyBhbmQgbmF0dXJlLiBbTXkgZnVsbCBhYm91dCBwYWdlIGlzIGhlcmVdKGh0dHBzOi8vbHVjYXNmYXJpYS5kZXYvYWJvdXQpLlxuXG5JIGFsc28gW3B1Ymxpc2ggYSBuZXdzbGV0dGVyXShodHRwOi8vbmV3c2xldHRlci5uYWdyaW5nYS5kZXYvKSBmb3IgQnJhemlsaWFuIGVuZ2luZWVycywgaWYgeW91J3JlIGxvb2tpbmcgdG8gZ2V0IHNvbWUgY2FyZWVyIGluc2lnaHRzLlxuXG5JIGRvbid0IGtub3cgaG93IGRpZCBJIGdldCBoZXJlLCBidXQgSSdsbCB0cnkgbXkgYmVzdCB0byB0ZWFjaCB5b3UgZXZlcnl0aGluZyBJIGxlYXJuIGFsb25nIHRoZSB3YXkuIiwic3F1ZWFrQ29tcGFueSI6bnVsbCwic3F1ZWFrQ29tcGFueVJvbGUiOiJQcm9kdWN0IEVuZ2luZWVyIiwic3F1ZWFrR2l0aHViIjoiaHR0cHM6Ly9naXRodWIuY29tL2x1Y2FzaGVyaXF1ZXMiLCJzcXVlYWtMaW5rZWRJbiI6Imh0dHBzOi8vd3d3LmxpbmtlZGluLmNvbS9pbi9sdWNhcy1mYXJpYS8iLCJzcXVlYWtMb2NhdGlvbiI6IkJyYXppbCIsInNxdWVha1R3aXR0ZXIiOiJodHRwczovL3guY29tL29uZWx1Y2FzZmFyaWEiLCJzcXVlYWtXZWJzaXRlIjoiaHR0cHM6Ly9sdWNhc2ZhcmlhLmRldi8ifSwidGltZXpvbmUiOiJBbWVyaWNhL1Nhb19QYXVsbyJ9";
    let body = Bytes::from(input);
    let result = decoding::decode_form_data(body, Some(Compression::Base64), None);

    assert!(result.is_ok(), "Failed to decode real world payload");
    let (request, _decoded) = result.unwrap();

    // Verify key fields from the decoded request
    assert_eq!(request.token, Some("sTMFPsFhdP1Ssg".to_string()));
    assert_eq!(request.distinct_id, Some("$posthog_cookieless".to_string()));

    // Verify we can handle the biography with newlines
    let person_properties = request
        .person_properties
        .expect("Missing person_properties");
    assert!(person_properties
        .get("squeakBiography")
        .unwrap()
        .as_str()
        .unwrap()
        .contains("\n"));
}

#[tokio::test]
async fn test_evaluate_feature_flags_multiple_flags() {
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let writer: Arc<dyn Client + Send + Sync> = setup_pg_writer_client(None);
    let cohort_cache = Arc::new(CohortCacheManager::new(reader.clone(), None, None));

    let context = TestContext::new(None).await;
    let team = context
        .insert_new_team(None)
        .await
        .expect("Failed to insert team in pg");

    let distinct_id = "user_distinct_id".to_string();
    context
        .insert_person(team.id, distinct_id.clone(), None)
        .await
        .expect("Failed to insert person");

    let feature_flag_list = vec![
        mock!(FeatureFlag,
            name: "Flag 1".mock_into(),
            key: "flag_1".mock_into(),
            team_id: team.id
        ),
        mock!(FeatureFlag,
            name: "Flag 2".mock_into(),
            id: 2,
            key: "flag_2".mock_into(),
            team_id: team.id,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![]),
                    rollout_percentage: Some(0.0),
                    ..Default::default()
                }],
                ..Default::default()
            }
        ),
    ]
    .mock_into();

    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: distinct_id.clone(),
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: reader.clone(),
        persons_writer: writer.clone(),
        non_persons_reader: reader.clone(),
        non_persons_writer: writer,
        cohort_cache: cohort_cache.clone(),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(reader.clone(), None, None)),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();
    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();

    assert!(!result.errors_while_computing_flags);
    assert!(result.flags["flag_1"].enabled);
    assert!(!result.flags["flag_2"].enabled);
    let legacy_response = LegacyFlagsResponse::from_response(result);
    assert!(!legacy_response.errors_while_computing_flags);
    assert_eq!(
        legacy_response.feature_flags["flag_1"],
        FlagValue::Boolean(true)
    );
    assert_eq!(
        legacy_response.feature_flags["flag_2"],
        FlagValue::Boolean(false)
    );
}

#[tokio::test]
async fn test_evaluate_feature_flags_details() {
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let writer: Arc<dyn Client + Send + Sync> = setup_pg_writer_client(None);
    let cohort_cache = Arc::new(CohortCacheManager::new(reader.clone(), None, None));
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();
    let distinct_id = "user123".to_string();
    context
        .insert_person(team.id, distinct_id.clone(), None)
        .await
        .expect("Failed to insert person");

    let feature_flag_list = vec![
        mock!(FeatureFlag,
            name: "Flag 1".mock_into(),
            key: "flag_1".mock_into(),
            team_id: team.id
        ),
        mock!(FeatureFlag,
            name: "Flag 2".mock_into(),
            id: 2,
            key: "flag_2".mock_into(),
            team_id: team.id,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![]),
                    rollout_percentage: Some(0.0),
                    ..Default::default()
                }],
                ..Default::default()
            }
        ),
    ]
    .mock_into();

    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: distinct_id.clone(),
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: reader.clone(),
        persons_writer: writer.clone(),
        non_persons_reader: reader.clone(),
        non_persons_writer: writer,
        cohort_cache: cohort_cache.clone(),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(reader.clone(), None, None)),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();
    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();

    assert!(!result.errors_while_computing_flags);

    assert_eq!(
        result.flags["flag_1"],
        FlagDetails {
            key: "flag_1".to_string(),
            enabled: true,
            variant: None,
            failed: false,
            reason: FlagEvaluationReason {
                code: "condition_match".to_string(),
                condition_index: Some(0),
                description: Some("Matched condition set 1".to_string()),
            },
            metadata: FlagDetailsMetadata {
                id: 1,
                version: 1,
                description: None,
                payload: None,
                has_experiment: false,
            },
            conditions: None,
            config_outcome: Default::default(),
        }
    );
    assert_eq!(
        result.flags["flag_2"],
        FlagDetails {
            key: "flag_2".to_string(),
            enabled: false,
            variant: None,
            failed: false,
            reason: FlagEvaluationReason {
                code: "out_of_rollout_bound".to_string(),
                condition_index: Some(0),
                description: Some("Out of rollout bound".to_string()),
            },
            metadata: FlagDetailsMetadata {
                id: 2,
                version: 1,
                description: None,
                payload: None,
                has_experiment: false,
            },
            conditions: None,
            config_outcome: Default::default(),
        }
    );
}

#[test]
fn test_flags_query_params_deserialization() {
    let json = r#"{
            "v": "1.0",
            "compression": "gzip",
            "lib_version": "2.0",
            "sent_at": 1234567890
        }"#;
    let params: FlagsQueryParams = serde_json::from_str(json).unwrap();
    assert_eq!(params.version, Some("1.0".to_string()));
    assert!(matches!(params.compression, Some(Compression::Gzip)));
    assert_eq!(params.lib_version, Some("2.0".to_string()));
    assert_eq!(params.sent_at, Some(1234567890));
}

#[test]
fn test_compression_deserialization() {
    assert_eq!(
        serde_json::from_str::<Compression>("\"gzip\"").unwrap(),
        Compression::Gzip
    );
    assert_eq!(
        serde_json::from_str::<Compression>("\"gzip-js\"").unwrap(),
        Compression::Gzip
    );
    // If "invalid" is actually deserialized to Unsupported, we should change our expectation
    assert_eq!(
        serde_json::from_str::<Compression>("\"invalid\"").unwrap(),
        Compression::Unsupported
    );
}

#[test]
fn test_flag_error_request_decoding() {
    let error = FlagError::RequestDecodingError("Test error".to_string());
    assert!(matches!(error, FlagError::RequestDecodingError(_)));
}

#[tokio::test]
async fn test_evaluate_feature_flags_with_overrides() {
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
            groups: vec![FlagPropertyGroup {
                properties: Some(vec![mock!(crate::properties::property_models::PropertyFilter,
                    key: "industry".mock_into(),
                    value: Some(json!("tech")),
                    prop_type: PropertyType::Group,
                    group_type_index: Some(0)
                )]),
                rollout_percentage: Some(100.0),
                ..Default::default()
            }],
            aggregation_group_type_index: Some(0),
            ..Default::default()
        }
    );
    let feature_flag_list = vec![flag].mock_into();

    let groups = HashMap::from([("project".to_string(), json!("project_123"))]);
    let group_property_overrides = HashMap::from([(
        "project".to_string(),
        HashMap::from([
            ("industry".to_string(), json!("tech")),
            ("$group_key".to_string(), json!("project_123")),
        ]),
    )]);

    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: "user123".to_string(),
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: context.persons_reader.clone(),
        persons_writer: context.persons_writer.clone(),
        non_persons_reader: context.non_persons_reader.clone(),
        non_persons_writer: context.non_persons_writer.clone(),
        cohort_cache: cohort_cache.clone(),
        group_type_cache: mock_group_type_cache([("project".to_string(), 0)].into_iter().collect()),
        person_property_overrides: None,
        group_property_overrides: Some(group_property_overrides),
        groups: Some(groups),
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();
    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();

    assert!(
        result.flags.contains_key("test_flag"),
        "test_flag not found in result flags"
    );
    let legacy_response = LegacyFlagsResponse::from_response(result);
    assert!(
        !legacy_response.errors_while_computing_flags,
        "Error while computing flags"
    );
    assert!(
        legacy_response.feature_flags.contains_key("test_flag"),
        "test_flag not found in result feature_flags"
    );

    let flag_value = legacy_response
        .feature_flags
        .get("test_flag")
        .expect("test_flag not found");

    assert_eq!(
        flag_value,
        &FlagValue::Boolean(true),
        "Flag value is not true as expected"
    );
}

#[tokio::test]
async fn test_long_distinct_id() {
    // distinct_id is CHAR(400)
    let long_id = "a".repeat(400);
    let context = TestContext::new(None).await;
    let cohort_cache = Arc::new(CohortCacheManager::new(
        context.non_persons_reader.clone(),
        None,
        None,
    ));
    let team = context.insert_new_team(None).await.unwrap();
    let distinct_id = long_id.to_string();
    context
        .insert_person(team.id, distinct_id.clone(), None)
        .await
        .expect("Failed to insert person");
    let flag = mock!(FeatureFlag, team_id: team.id);

    let feature_flag_list = vec![flag].mock_into();

    let evaluation_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: long_id,
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: context.persons_reader.clone(),
        persons_writer: context.persons_writer.clone(),
        non_persons_reader: context.non_persons_reader.clone(),
        non_persons_writer: context.non_persons_writer.clone(),
        cohort_cache: cohort_cache.clone(),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        )),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();
    let result = evaluate_feature_flags(evaluation_context, request_id)
        .await
        .unwrap();

    let legacy_response = LegacyFlagsResponse::from_response(result);

    assert!(!legacy_response.errors_while_computing_flags);
    assert_eq!(
        legacy_response.feature_flags["test_flag"],
        FlagValue::Boolean(true)
    );
}

#[test]
fn test_process_group_property_overrides() {
    // Test case 1: Both groups and existing overrides
    let groups = HashMap::from([
        ("project".to_string(), json!("project_123")),
        ("organization".to_string(), json!("org_456")),
    ]);

    let mut existing_overrides = HashMap::new();
    let mut project_props = HashMap::new();
    project_props.insert("industry".to_string(), json!("tech"));
    existing_overrides.insert("project".to_string(), project_props);

    let result =
        properties::get_group_property_overrides(Some(groups.clone()), Some(existing_overrides));

    assert!(result.is_some());
    let result = result.unwrap();

    // Check project properties
    let project_props = result.get("project").expect("Project properties missing");
    assert_eq!(project_props.get("industry"), Some(&json!("tech")));
    assert_eq!(project_props.get("$group_key"), Some(&json!("project_123")));

    // Check organization properties
    let org_props = result
        .get("organization")
        .expect("Organization properties missing");
    assert_eq!(org_props.get("$group_key"), Some(&json!("org_456")));

    // Test case 2: Only groups, no existing overrides
    let result = properties::get_group_property_overrides(Some(groups.clone()), None);

    assert!(result.is_some());
    let result = result.unwrap();
    assert_eq!(result.len(), 2);
    assert_eq!(
        result.get("project").unwrap().get("$group_key"),
        Some(&json!("project_123"))
    );

    // Test case 3: No groups, only existing overrides
    let mut existing_overrides = HashMap::new();
    let mut project_props = HashMap::new();
    project_props.insert("industry".to_string(), json!("tech"));
    existing_overrides.insert("project".to_string(), project_props);

    let result = properties::get_group_property_overrides(None, Some(existing_overrides.clone()));

    assert!(result.is_some());
    assert_eq!(result.unwrap(), existing_overrides);

    // Test case 4: Neither groups nor existing overrides
    let result = properties::get_group_property_overrides(None, None);
    assert!(result.is_none());
}

#[test]
fn test_decode_request_content_types() {
    let test_json = r#"{"token": "test_token", "distinct_id": "user123"}"#;
    let body = Bytes::from(test_json);
    let meta = FlagsQueryParams::default();

    // Test application/json
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/json".parse().unwrap());
    let result = decoding::decode_request(&headers, body.clone(), &meta);
    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));

    // Test text/plain
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "text/plain".parse().unwrap());
    let result = decoding::decode_request(&headers, body.clone(), &meta);
    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));

    // Test application/json with charset
    let mut headers = HeaderMap::new();
    headers.insert(
        CONTENT_TYPE,
        "application/json; charset=utf-8".parse().unwrap(),
    );
    let result = decoding::decode_request(&headers, body.clone(), &meta);
    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));

    // Test default when no content type is provided
    let headers = HeaderMap::new();
    let result = decoding::decode_request(&headers, body.clone(), &meta);
    assert!(result.is_ok());
    let (request, _decoded) = result.unwrap();
    assert_eq!(request.token, Some("test_token".to_string()));
    assert_eq!(request.distinct_id, Some("user123".to_string()));

    // Test unsupported content type
    let mut headers = HeaderMap::new();
    headers.insert(CONTENT_TYPE, "application/xml".parse().unwrap());
    let result = decoding::decode_request(&headers, body, &meta);
    assert!(matches!(result, Err(FlagError::RequestDecodingError(_))));
}

#[tokio::test]
async fn test_fetch_and_filter_flags() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    // Create a mix of survey and non-survey flags
    let flags = vec![
        mock!(FeatureFlag,
            name: "Survey Flag 1".mock_into(),
            key: format!("{}{}", SURVEY_TARGETING_FLAG_PREFIX, "survey1"),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
        mock!(FeatureFlag,
            name: "Survey Flag 2".mock_into(),
            id: 2,
            key: format!("{}{}", SURVEY_TARGETING_FLAG_PREFIX, "survey2"),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
        mock!(FeatureFlag,
            name: "Regular Flag 1".mock_into(),
            id: 3,
            key: "regular_flag1".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
        mock!(FeatureFlag,
            name: "Regular Flag 2".mock_into(),
            id: 4,
            key: "regular_flag2".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
    ];

    // Insert flags into redis
    let flags_json = serde_json::to_string(&flags).unwrap();
    insert_flags_for_team_in_redis(redis_client.clone(), team.id, Some(flags_json))
        .await
        .unwrap();

    // Test 1: only_evaluate_survey_feature_flags = true
    let query_params = FlagsQueryParams {
        only_evaluate_survey_feature_flags: Some(true),
        ..Default::default()
    };
    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &axum::http::HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    // All flags remain in the Vec; non-survey flags are in the filter set
    assert_eq!(result.flags.len(), 4);
    let active_flags: Vec<_> = result
        .flags
        .iter()
        .filter(|f| !result.filtered_out_flag_ids.contains(&f.id))
        .collect();
    assert_eq!(active_flags.len(), 2);
    assert!(active_flags
        .iter()
        .all(|f| f.key.starts_with(SURVEY_TARGETING_FLAG_PREFIX)));

    // Test 2: only_evaluate_survey_feature_flags = false
    let query_params = FlagsQueryParams {
        only_evaluate_survey_feature_flags: Some(false),
        ..Default::default()
    };
    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &axum::http::HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(result.flags.len(), 4);

    // Test 3: only_evaluate_survey_feature_flags not set
    let query_params = FlagsQueryParams::default();
    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &axum::http::HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert_eq!(result.flags.len(), 4);
    assert!(result
        .flags
        .iter()
        .any(|f| !f.key.starts_with(SURVEY_TARGETING_FLAG_PREFIX)));

    // Test 4: Survey filter only (flag_keys filtering now happens in evaluation logic)
    let query_params = FlagsQueryParams {
        only_evaluate_survey_feature_flags: Some(true),
        ..Default::default()
    };

    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &axum::http::HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    // All flags remain in the Vec; non-survey flags are in the filter set
    assert_eq!(result.flags.len(), 4);
    let active_flags: Vec<_> = result
        .flags
        .iter()
        .filter(|f| !result.filtered_out_flag_ids.contains(&f.id))
        .collect();
    assert_eq!(active_flags.len(), 2);
    assert!(active_flags
        .iter()
        .all(|f| f.key.starts_with(SURVEY_TARGETING_FLAG_PREFIX)));
}

#[tokio::test]
async fn test_fetch_and_filter_preserves_evaluation_metadata() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    let flags = vec![
        mock!(FeatureFlag,
            name: "Flag A".mock_into(),
            key: "flag_a".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
        mock!(FeatureFlag,
            name: "Flag B".mock_into(),
            id: 2,
            key: "flag_b".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
    ];

    // Write to cache WITH evaluation_metadata
    let eval_metadata = EvaluationMetadata {
        dependency_stages: vec![vec![1], vec![2]],
        flags_with_missing_deps: vec![],
        transitive_deps: HashMap::from([(2, std::collections::HashSet::from([1]))]),
        ..Default::default()
    };
    let wrapper = HypercacheFlagsWrapper {
        flags: flags.clone(),
        evaluation_metadata: eval_metadata,
        cohorts: None,
    };
    let json_string = serde_json::to_string(&wrapper).unwrap();
    let pickled_bytes = serde_pickle::to_vec(&json_string, Default::default()).unwrap();
    let cache_key = format!("posthog:1:cache/teams/{}/feature_flags/flags.json", team.id);
    redis_client
        .set_bytes(cache_key, pickled_bytes, None)
        .await
        .unwrap();

    let query_params = FlagsQueryParams::default();
    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &axum::http::HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();

    assert_eq!(result.flags.len(), 2);
    let ctx = &result.evaluation_metadata;
    assert_eq!(ctx.dependency_stages, vec![vec![1], vec![2]]);
    assert!(ctx.flags_with_missing_deps.is_empty());
    assert!(ctx.transitive_deps.contains_key(&2));
}

/// Historical test evaluation ships a reconstructed soft-deleted flag as an
/// override. The team's cached flag list excludes deleted flags, so the
/// override's key is absent from it: `fetch_and_filter` must add the override
/// to the list, leave it un-filtered, and stage it in the evaluation metadata
/// (a flag absent from `dependency_stages` is never evaluated and would be
/// miscounted as a cycle participant).
#[tokio::test]
async fn test_fetch_and_filter_override_adds_flag_missing_from_team_list() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    // The team's list carries only the live flag; the soft-deleted flag (id 2)
    // is excluded at cache-write time, exactly like production.
    let flags = vec![mock!(FeatureFlag,
        name: "Live flag".mock_into(),
        id: 1,
        key: "live-flag".mock_into(),
        team_id: team.id,
        filters: FlagFilters::default()
    )];
    let eval_metadata = EvaluationMetadata {
        dependency_stages: vec![vec![1]],
        flags_with_missing_deps: vec![],
        transitive_deps: HashMap::from([(1, std::collections::HashSet::new())]),
        ..Default::default()
    };
    let wrapper = HypercacheFlagsWrapper {
        flags: flags.clone(),
        evaluation_metadata: eval_metadata,
        cohorts: None,
    };
    let json_string = serde_json::to_string(&wrapper).unwrap();
    write_flags_wire_json_to_redis(redis_client.clone(), team.id, json_string)
        .await
        .unwrap();

    let override_def = json!({
        "id": 2,
        "team_id": team.id,
        "name": "Reconstructed deleted flag",
        "key": "deleted-flag",
        "filters": { "groups": [{"properties": [], "rollout_percentage": 100}] },
        "deleted": false,
        "active": true,
    });
    let overrides: HashMap<String, Value> =
        HashMap::from([("deleted-flag".to_string(), override_def)]);

    let query_params = FlagsQueryParams::default();
    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &HeaderMap::new(),
        None,
        None,
        Some(&overrides),
    )
    .await
    .unwrap();

    assert_eq!(
        result.flags.len(),
        2,
        "override for a key absent from the team's list must be added, not dropped"
    );
    let added = result
        .flags
        .iter()
        .find(|f| f.key == "deleted-flag")
        .expect("added flag must be in the list");
    assert!(
        !result.filtered_out_flag_ids.contains(&added.id),
        "added flag must not be filtered out"
    );
    let staged: Vec<i32> = result
        .evaluation_metadata
        .dependency_stages
        .iter()
        .flatten()
        .copied()
        .collect();
    assert!(
        staged.contains(&added.id),
        "added flag must appear in a dependency stage or it is never evaluated (stages: {staged:?})"
    );
}

/// When an override adds a flag, `fetch_and_filter` recomputes the evaluation
/// metadata. The recompute must keep the read-time `has_unparseable_flags`
/// marker, or a partial evaluation would stop reporting
/// `errorsWhileComputingFlags`.
#[tokio::test]
async fn test_fetch_and_filter_override_add_preserves_unparseable_marker() {
    use crate::flags::test_helpers::payload_with_unparseable_flag;

    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    let json_string = payload_with_unparseable_flag(team.id).to_string();
    write_flags_wire_json_to_redis(redis_client.clone(), team.id, json_string)
        .await
        .unwrap();

    let override_def = json!({
        "id": 99,
        "team_id": team.id,
        "name": "Reconstructed deleted flag",
        "key": "deleted-flag",
        "filters": { "groups": [{"properties": [], "rollout_percentage": 100}] },
        "deleted": false,
        "active": true,
    });
    let overrides: HashMap<String, Value> =
        HashMap::from([("deleted-flag".to_string(), override_def)]);

    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &FlagsQueryParams::default(),
        &HeaderMap::new(),
        None,
        None,
        Some(&overrides),
    )
    .await
    .unwrap();

    assert!(
        result.flags.iter().any(|f| f.key == "deleted-flag"),
        "override must be added"
    );
    assert!(
        result.evaluation_metadata.has_unparseable_flags,
        "metadata recompute must keep the unparseable-flags marker"
    );
}

/// The cached cohort list only holds cohorts the team's live flags reference,
/// and the matcher treats a present list as complete. An override can name a
/// cohort outside that list (a reconstructed deleted flag's cohort), so
/// `fetch_and_filter` must drop the scoped list when an override was applied,
/// which makes the matcher load the team's full cohort set instead. Without
/// an override, the cached list passes through untouched.
#[tokio::test]
async fn test_fetch_and_filter_override_drops_scoped_cohort_list() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    let flags = vec![mock!(FeatureFlag,
        name: "Live flag".mock_into(),
        id: 1,
        key: "live-flag".mock_into(),
        team_id: team.id,
        filters: FlagFilters::default()
    )];
    let eval_metadata = EvaluationMetadata {
        dependency_stages: vec![vec![1]],
        flags_with_missing_deps: vec![],
        transitive_deps: HashMap::from([(1, std::collections::HashSet::new())]),
        ..Default::default()
    };
    // What Django writes when no live flag targets a cohort: an empty list,
    // not a missing one.
    let wrapper = HypercacheFlagsWrapper {
        flags: flags.clone(),
        evaluation_metadata: eval_metadata,
        cohorts: Some(vec![]),
    };
    let json_string = serde_json::to_string(&wrapper).unwrap();
    write_flags_wire_json_to_redis(redis_client.clone(), team.id, json_string)
        .await
        .unwrap();

    // Without an override the scoped list passes through.
    let no_override = fetch_and_filter(
        &flag_service,
        team.id,
        &FlagsQueryParams::default(),
        &HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .unwrap();
    assert!(
        no_override.cohorts.is_some(),
        "without overrides the cached cohort list must pass through"
    );

    let override_def = json!({
        "id": 2,
        "team_id": team.id,
        "name": "Reconstructed deleted flag",
        "key": "deleted-flag",
        "filters": { "groups": [{"properties": [], "rollout_percentage": 100}] },
        "deleted": false,
        "active": true,
    });
    let overrides: HashMap<String, Value> =
        HashMap::from([("deleted-flag".to_string(), override_def)]);

    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &FlagsQueryParams::default(),
        &HeaderMap::new(),
        None,
        None,
        Some(&overrides),
    )
    .await
    .unwrap();

    assert!(
        result.flags.iter().any(|f| f.key == "deleted-flag"),
        "override must be added"
    );
    assert!(
        result.cohorts.is_none(),
        "an applied override must drop the scoped cohort list so the matcher loads the full set"
    );
}

/// A REPLACED flag's historical version can depend on flags its live version
/// does not. The recompute must run for replacements too, or the cached
/// `transitive_deps` would leave the dependency unevaluated and the condition
/// would read as a silent non-match.
#[tokio::test]
async fn test_fetch_and_filter_replace_override_recomputes_metadata() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    // Two independent live flags: the cached metadata has no edges.
    let flags = vec![
        mock!(FeatureFlag,
            name: "Flag A".mock_into(),
            id: 1,
            key: "flag-a".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
        mock!(FeatureFlag,
            name: "Flag B".mock_into(),
            id: 2,
            key: "flag-b".mock_into(),
            team_id: team.id,
            filters: FlagFilters::default()
        ),
    ];
    let eval_metadata = EvaluationMetadata {
        dependency_stages: vec![vec![1, 2]],
        flags_with_missing_deps: vec![],
        transitive_deps: HashMap::from([
            (1, std::collections::HashSet::new()),
            (2, std::collections::HashSet::new()),
        ]),
        ..Default::default()
    };
    let wrapper = HypercacheFlagsWrapper {
        flags: flags.clone(),
        evaluation_metadata: eval_metadata,
        cohorts: Some(vec![]),
    };
    let json_string = serde_json::to_string(&wrapper).unwrap();
    write_flags_wire_json_to_redis(redis_client.clone(), team.id, json_string)
        .await
        .unwrap();

    // The historical version of flag-a depended on flag-b.
    let override_def = json!({
        "id": 1,
        "team_id": team.id,
        "name": "Flag A at the timestamp",
        "key": "flag-a",
        "filters": { "groups": [{
            "properties": [{
                "key": "2",
                "type": "flag",
                "value": "true",
                "operator": "flag_evaluates_to",
            }],
            "rollout_percentage": 100,
        }] },
        "deleted": false,
        "active": true,
    });
    let overrides: HashMap<String, Value> = HashMap::from([("flag-a".to_string(), override_def)]);

    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &FlagsQueryParams::default(),
        &HeaderMap::new(),
        None,
        None,
        Some(&overrides),
    )
    .await
    .unwrap();

    assert_eq!(
        result.evaluation_metadata.transitive_deps.get(&1),
        Some(&std::collections::HashSet::from([2])),
        "replace-path override must recompute transitive deps (got {:?})",
        result.evaluation_metadata.transitive_deps
    );
    assert!(
        result.cohorts.is_none(),
        "an applied override must drop the scoped cohort list"
    );
}

/// An added flag can depend on a flag that is itself still deleted and so
/// absent from the merged list. The metadata recompute must mark the added
/// flag as missing a dependency (it then fails closed), and the live flag
/// must stay staged.
#[tokio::test]
async fn test_fetch_and_filter_override_add_with_missing_dependency_fails_closed() {
    let redis_client = setup_redis_client(None).await;
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;
    let flag_service = FlagService::new(
        redis_client.clone(),
        reader.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::new(FlagDefinitionsCache::disabled()),
        NegativeCache::new(100, 300),
        false,
    );
    let context = TestContext::new(None).await;
    let team = context.insert_new_team(None).await.unwrap();

    let flags = vec![mock!(FeatureFlag,
        name: "Live flag".mock_into(),
        id: 1,
        key: "live-flag".mock_into(),
        team_id: team.id,
        filters: FlagFilters::default()
    )];
    let eval_metadata = EvaluationMetadata {
        dependency_stages: vec![vec![1]],
        flags_with_missing_deps: vec![],
        transitive_deps: HashMap::from([(1, std::collections::HashSet::new())]),
        ..Default::default()
    };
    let wrapper = HypercacheFlagsWrapper {
        flags: flags.clone(),
        evaluation_metadata: eval_metadata,
        cohorts: None,
    };
    let json_string = serde_json::to_string(&wrapper).unwrap();
    write_flags_wire_json_to_redis(redis_client.clone(), team.id, json_string)
        .await
        .unwrap();

    // The added flag depends on flag id 99999, which is in no list (e.g. a
    // dependency deleted in the same bulk delete).
    let override_def = json!({
        "id": 2,
        "team_id": team.id,
        "name": "Reconstructed deleted flag",
        "key": "deleted-flag",
        "filters": { "groups": [{
            "properties": [{
                "key": "99999",
                "type": "flag",
                "value": "true",
                "operator": "flag_evaluates_to",
            }],
            "rollout_percentage": 100,
        }] },
        "deleted": false,
        "active": true,
    });
    let overrides: HashMap<String, Value> =
        HashMap::from([("deleted-flag".to_string(), override_def)]);

    let result = fetch_and_filter(
        &flag_service,
        team.id,
        &FlagsQueryParams::default(),
        &HeaderMap::new(),
        None,
        None,
        Some(&overrides),
    )
    .await
    .unwrap();

    let added = result
        .flags
        .iter()
        .find(|f| f.key == "deleted-flag")
        .expect("added flag must be in the list");
    assert!(
        result
            .evaluation_metadata
            .flags_with_missing_deps
            .contains(&added.id),
        "added flag with an unresolvable dependency must be marked missing-deps (got {:?})",
        result.evaluation_metadata.flags_with_missing_deps
    );
    let staged: Vec<i32> = result
        .evaluation_metadata
        .dependency_stages
        .iter()
        .flatten()
        .copied()
        .collect();
    assert!(
        staged.contains(&1),
        "live flag must stay staged (stages: {staged:?})"
    );
}

/// Two `fetch_and_filter` calls against a primed `FlagDefinitionsCache` must
/// share the same `Arc<[FeatureFlag]>` and `Arc<EvaluationMetadata>` — i.e.
/// `fetch_and_filter` must not deep-clone either field.
#[tokio::test]
async fn test_fetch_and_filter_shares_prepared_arcs_across_requests() {
    use crate::flags::test_helpers::update_flags_in_hypercache;
    use crate::utils::test_utils::insert_new_team_in_redis;

    let redis_client = setup_redis_client(None).await;
    let pg_client: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let team_hypercache_reader = setup_team_hypercache_reader(redis_client.clone()).await;
    let hypercache_reader = setup_hypercache_reader(redis_client.clone()).await;

    let team = insert_new_team_in_redis(redis_client.clone())
        .await
        .expect("insert team");

    // A real (non-disabled) cache; default config matches production.
    let real_cache = Arc::new(FlagDefinitionsCache::new(None, None));
    let flag_service = FlagService::new(
        redis_client.clone(),
        pg_client.clone(),
        team_hypercache_reader,
        hypercache_reader,
        Arc::clone(&real_cache),
        NegativeCache::new(100, 300),
        false,
    );

    let flags_vec = vec![mock!(FeatureFlag,
        name: "Flag A".mock_into(),
        id: 1,
        key: "flag_a".mock_into(),
        team_id: team.id,
        filters: FlagFilters::default()
    )];
    let mock_flags = crate::flags::flag_models::FeatureFlagList {
        flags: crate::flags::feature_flag_list::PreparedFlags::seal(flags_vec.clone()),
        evaluation_metadata: Arc::new(EvaluationMetadata::single_stage(&flags_vec)),
        ..Default::default()
    };
    update_flags_in_hypercache(redis_client.clone(), team.id, &mock_flags, None)
        .await
        .expect("write hypercache");

    let query_params = FlagsQueryParams::default();
    let first = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .expect("first fetch");
    let second = fetch_and_filter(
        &flag_service,
        team.id,
        &query_params,
        &HeaderMap::new(),
        None,
        None,
        None,
    )
    .await
    .expect("second fetch");

    assert!(
        Arc::ptr_eq(first.flags.as_arc(), second.flags.as_arc()),
        "second fetch_and_filter must share the cached flag slice (Arc::ptr_eq)",
    );
    assert!(
        Arc::ptr_eq(&first.evaluation_metadata, &second.evaluation_metadata),
        "second fetch_and_filter must share the cached evaluation_metadata Arc",
    );
    assert!(first.cohorts.is_none());
    assert!(second.cohorts.is_none());
}

#[test]
fn test_disable_flags_request_parsing() {
    // Test that disable_flags=true is properly parsed and detected

    // Test case 1: disable_flags=true should be detected
    let payload_with_disable = json!({
        "token": "test_token",
        "distinct_id": "test_user",
        "disable_flags": true
    });

    let bytes = Bytes::from(payload_with_disable.to_string());
    let request = crate::flags::flag_request::FlagRequest::from_bytes(bytes)
        .expect("Failed to parse request with disable_flags=true");

    assert!(
        request.is_flags_disabled(),
        "disable_flags=true should be detected"
    );

    // Test case 2: disable_flags=false should NOT be detected as disabled
    let payload_with_enable = json!({
        "token": "test_token",
        "distinct_id": "test_user",
        "disable_flags": false
    });

    let bytes = Bytes::from(payload_with_enable.to_string());
    let request = crate::flags::flag_request::FlagRequest::from_bytes(bytes)
        .expect("Failed to parse request with disable_flags=false");

    assert!(
        !request.is_flags_disabled(),
        "disable_flags=false should not be detected as disabled"
    );

    // Test case 3: No disable_flags field should default to enabled
    let payload_default = json!({
        "token": "test_token",
        "distinct_id": "test_user"
    });

    let bytes = Bytes::from(payload_default.to_string());
    let request = crate::flags::flag_request::FlagRequest::from_bytes(bytes)
        .expect("Failed to parse request without disable_flags");

    assert!(
        !request.is_flags_disabled(),
        "Default should be flags enabled"
    );
}

#[test]
fn test_logs_config_serialization_enabled() {
    use crate::api::types::ConfigResponse;

    let mut config = ConfigResponse::new();
    config.set("logs", serde_json::json!({"captureConsoleLogs": true}));

    let serialized = serde_json::to_string(&config).expect("Failed to serialize");
    assert!(serialized.contains("\"logs\""));
    assert!(serialized.contains("\"captureConsoleLogs\":true"));
}

#[test]
fn test_logs_config_serialization_disabled() {
    use crate::api::types::ConfigResponse;

    let config = ConfigResponse::default();

    let serialized = serde_json::to_string(&config).expect("Failed to serialize");
    // Empty config should serialize to empty object
    assert_eq!(serialized, "{}");
}

#[test]
fn test_flags_response_with_logs_config() {
    use crate::api::types::FlagsResponse;
    use std::collections::HashMap;

    let mut response = FlagsResponse::new(false, HashMap::new(), None, Uuid::new_v4());

    response
        .config
        .set("logs", serde_json::json!({"captureConsoleLogs": true}));

    let serialized = serde_json::to_string(&response).expect("Failed to serialize");
    assert!(serialized.contains("\"logs\":{\"captureConsoleLogs\":true}"));
}

/// Exercises the parallel evaluation path (rayon::spawn + oneshot channel) by
/// setting `parallel_eval_threshold: 1` so even 2 flags trigger it. Asserts
/// the results are identical to the sequential path.
#[tokio::test]
async fn test_parallel_path_matches_sequential_results() {
    let reader: Arc<dyn Client + Send + Sync> = setup_pg_reader_client(None);
    let writer: Arc<dyn Client + Send + Sync> = setup_pg_writer_client(None);
    let context = TestContext::new(None).await;
    let team = context
        .insert_new_team(None)
        .await
        .expect("Failed to insert team in pg");

    let distinct_id = "parallel_test_user".to_string();
    context
        .insert_person(team.id, distinct_id.clone(), None)
        .await
        .expect("Failed to insert person");

    let flags = vec![
        mock!(FeatureFlag,
            name: "Always On".mock_into(),
            key: "always_on".mock_into(),
            team_id: team.id
        ),
        mock!(FeatureFlag,
            name: "Always Off".mock_into(),
            id: 2,
            key: "always_off".mock_into(),
            team_id: team.id,
            filters: FlagFilters {
                groups: vec![FlagPropertyGroup {
                    properties: Some(vec![]),
                    rollout_percentage: Some(0.0),
                    ..Default::default()
                }],
                ..Default::default()
            }
        ),
        mock!(FeatureFlag,
            name: "Deleted Flag".mock_into(),
            id: 3,
            key: "deleted_flag".mock_into(),
            deleted: true,
            team_id: team.id
        ),
        mock!(FeatureFlag,
            name: "Inactive Flag".mock_into(),
            id: 4,
            key: "inactive_flag".mock_into(),
            active: false,
            team_id: team.id
        ),
    ];

    // Flag id=4 is inactive (active=false), so it must be in the filter set
    let filtered_out_flag_ids = std::collections::HashSet::from([4]);

    let seq_flag_list =
        flag_list_with_metadata_and_filter(flags.clone(), filtered_out_flag_ids.clone());
    let par_flag_list = flag_list_with_metadata_and_filter(flags, filtered_out_flag_ids);

    // Run sequential (threshold = 100, well above 4 flags)
    let sequential_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: distinct_id.clone(),
        device_id: None,
        feature_flags: seq_flag_list,
        persons_reader: reader.clone(),
        persons_writer: writer.clone(),
        non_persons_reader: reader.clone(),
        non_persons_writer: writer.clone(),
        cohort_cache: Arc::new(CohortCacheManager::new(reader.clone(), None, None)),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(reader.clone(), None, None)),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };
    let sequential_result = evaluate_feature_flags(sequential_context, Uuid::new_v4())
        .await
        .unwrap();

    // Run parallel (threshold = 1, forces rayon+oneshot for any batch >= 1)
    let parallel_context = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: distinct_id.clone(),
        device_id: None,
        feature_flags: par_flag_list,
        persons_reader: reader.clone(),
        persons_writer: writer.clone(),
        non_persons_reader: reader.clone(),
        non_persons_writer: writer.clone(),
        cohort_cache: Arc::new(CohortCacheManager::new(reader.clone(), None, None)),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(reader.clone(), None, None)),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 1,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: Arc::new(NoOpCohortMembershipProvider),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };
    let parallel_result = evaluate_feature_flags(parallel_context, Uuid::new_v4())
        .await
        .unwrap();

    // Both paths should produce identical flag results
    assert_eq!(
        sequential_result.errors_while_computing_flags,
        parallel_result.errors_while_computing_flags,
        "error state mismatch"
    );
    assert_eq!(
        sequential_result.flags.len(),
        parallel_result.flags.len(),
        "flag count mismatch: sequential={:?}, parallel={:?}",
        sequential_result.flags.keys().collect::<Vec<_>>(),
        parallel_result.flags.keys().collect::<Vec<_>>(),
    );
    for (key, seq_details) in &sequential_result.flags {
        let par_details = parallel_result
            .flags
            .get(key)
            .unwrap_or_else(|| panic!("flag '{key}' missing from parallel results"));
        assert_eq!(
            seq_details, par_details,
            "flag '{key}' differs between sequential and parallel"
        );
    }
}

#[tokio::test]
async fn test_realtime_cohort_evaluation_setting_behavior() {
    // This test replaces tautological assertions that always pass with meaningful tests
    // that verify the realtime cohort evaluation setting actually affects behavior.
    let context = TestContext::new(None).await;
    let team = context
        .insert_new_team(None)
        .await
        .expect("Failed to insert team in pg");

    let distinct_id = "test-user".to_string();

    // Insert a person to ensure we get a valid person UUID for evaluation
    context
        .insert_person(team.id, distinct_id.clone(), None)
        .await
        .expect("Failed to insert person");

    // Create a simple flag without cohort dependencies to focus on the provider behavior
    let flag = mock!(FeatureFlag,
        name: "Simple Flag".mock_into(),
        key: "simple_flag".mock_into(),
        team_id: team.id
    );

    let feature_flag_list: FeatureFlagList = vec![flag].mock_into();

    // Test with realtime cohort evaluation DISABLED
    let provider_disabled = Arc::new(CountingCohortMembershipProvider::new());
    let evaluation_context_disabled = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id: distinct_id.clone(),
        device_id: None,
        feature_flags: feature_flag_list.clone(),
        persons_reader: context.persons_reader.clone(),
        persons_writer: context.persons_writer.clone(),
        non_persons_reader: context.non_persons_reader.clone(),
        non_persons_writer: context.non_persons_writer.clone(),
        cohort_cache: Arc::new(CohortCacheManager::new(
            context.persons_reader.clone(),
            None,
            None,
        )),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        )),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: provider_disabled.clone(),
        enable_realtime_cohort_evaluation: false,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    // Test with realtime cohort evaluation ENABLED
    let provider_enabled = Arc::new(CountingCohortMembershipProvider::new());
    let evaluation_context_enabled = FeatureFlagEvaluationContext {
        team_id: team.id,
        team_timezone: chrono_tz::Tz::UTC,
        distinct_id,
        device_id: None,
        feature_flags: feature_flag_list,
        persons_reader: context.persons_reader.clone(),
        persons_writer: context.persons_writer.clone(),
        non_persons_reader: context.non_persons_reader.clone(),
        non_persons_writer: context.non_persons_writer.clone(),
        cohort_cache: Arc::new(CohortCacheManager::new(
            context.persons_reader.clone(),
            None,
            None,
        )),
        group_type_cache: Arc::new(GroupTypeCacheManager::new(
            context.non_persons_reader.clone(),
            None,
            None,
        )),
        person_property_overrides: None,
        group_property_overrides: None,
        groups: None,
        hash_key_override: None,
        known_absent_properties: Default::default(),
        flag_keys: None,
        optimize_experience_continuity_lookups: false,
        parallel_eval_threshold: 100,
        rayon_dispatcher: crate::rayon_dispatcher::RayonDispatcher::new(2, None),
        skip_writes: false,
        cohort_membership_provider: provider_enabled.clone(),
        enable_realtime_cohort_evaluation: true,
        use_explicit_exact_matching: false,
        null_counts_as_not_set: false,
        membership_stamp_policy: MembershipStampPolicy::default(),
        detailed_analysis: false,
        only_use_override_person_properties: false,
        persons_db_deadline: None,
        account_property_fetch_enabled: true,
    };

    let request_id = Uuid::new_v4();

    // Evaluate flags with both settings
    let result_disabled = evaluate_feature_flags(evaluation_context_disabled, request_id).await;
    let result_enabled = evaluate_feature_flags(evaluation_context_enabled, request_id).await;

    // Both evaluations should succeed
    assert!(
        result_disabled.is_ok(),
        "Flag evaluation should succeed with realtime cohorts disabled"
    );
    assert!(
        result_enabled.is_ok(),
        "Flag evaluation should succeed with realtime cohorts enabled"
    );

    // For flags without cohort dependencies, both providers should have the same call count (0)
    // This is a meaningful assertion because it verifies that the evaluation setting doesn't
    // spuriously call the provider when there are no realtime cohorts to evaluate
    assert_eq!(
        provider_disabled.call_count(),
        provider_enabled.call_count(),
        "Provider call counts should be identical when no realtime cohorts are present"
    );

    // Verify the call count is actually 0 for this scenario
    assert_eq!(
        provider_disabled.call_count(),
        0,
        "Provider should not be called when flags have no cohort dependencies"
    );
}

#[test]
fn test_apply_minimal_flag_called_events_sets_true_when_team_gated() {
    let mut response = FlagsResponse::new(false, HashMap::new(), None, Uuid::new_v4());
    let team = Team {
        minimal_flag_called_events: true,
        ..Default::default()
    };

    apply_minimal_flag_called_events(&mut response, &team);

    assert_eq!(response.minimal_flag_called_events, Some(true));
}

#[test]
fn test_apply_minimal_flag_called_events_leaves_none_when_team_ungated() {
    let mut response = FlagsResponse::new(false, HashMap::new(), None, Uuid::new_v4());
    let team = Team::default();

    apply_minimal_flag_called_events(&mut response, &team);

    assert_eq!(
        response.minimal_flag_called_events, None,
        "absence, not Some(false), is the full-events signal SDKs rely on"
    );
}
