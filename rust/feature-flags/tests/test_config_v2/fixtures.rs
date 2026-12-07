use std::collections::BTreeSet;
use std::path::PathBuf;

use serde_json::{json, Value};

use super::{config, person_property_cases, read, result};
use feature_flags::flags::config_v2::{
    ParseError, CONFIG_FIELDS, EXPERIMENT_FIELDS, HOLDOUT_FIELDS, MAX_PREDICATES, MAX_RULES,
    MAX_SEED_LENGTH, MAX_VARIANTS, MIN_VARIANTS, PERCENTAGE_ROLLOUT_FIELDS, PROPERTY_FIELDS,
    TARGETED_RELEASE_FIELDS, TARGETING_FIELDS, VARIANT_FIELDS,
};
use feature_flags::flags::flag_models::FeatureFlag;

fn root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/rules_v2_contract")
}

fn load(path: &str) -> Value {
    serde_json::from_slice(&std::fs::read(root().join(path)).unwrap()).unwrap()
}

#[test]
fn released_config_cases_distinguish_schema_expectations_from_supported_families() {
    let manifest = load("manifest.json");
    #[derive(Default, Debug, PartialEq)]
    struct Totals {
        supported: usize,
        valid_but_unsupported: usize,
        malformed: usize,
        limit_exceeded: usize,
        unsupported: usize,
        rejected_before_parsing: usize,
    }
    let mut totals = Totals::default();
    for fixture in manifest["artifacts"].as_array().unwrap() {
        let path = fixture["path"].as_str().unwrap();
        if !path.starts_with("fixtures/config/") {
            continue;
        }
        let document = load(path);
        let flag = read(document.clone());
        let parsed = flag.filters.non_v1.as_ref().unwrap().parsed_v2.as_ref();
        if fixture["expected"] == "valid" {
            if [
                "boolean_all_rule_types.json",
                "version_float_literal.json",
                "boolean_targeted_and_percentage_rollout.json",
                "reserved_number_value.json",
                "reserved_object_value.json",
                "object_value_max_depth.json",
                "experiment_rule_local_holdout.json",
                "predicate_value_shapes.json",
            ]
            .iter()
            .any(|name| path.ends_with(name))
            {
                assert!(parsed.unwrap().is_ok(), "{path}: {parsed:?}");
                totals.supported += 1;
            } else {
                assert!(
                    matches!(parsed, Some(Err(ParseError::Unsupported(_)))),
                    "{path}: {parsed:?}"
                );
                totals.valid_but_unsupported += 1;
            }
        } else {
            let name = PathBuf::from(path)
                .file_stem()
                .unwrap()
                .to_str()
                .unwrap()
                .to_owned();
            let expected = invalid_fixture_error(&name);
            assert_eq!(
                parsed.map(|result| *result.as_ref().unwrap_err()),
                expected,
                "{path}"
            );
            match expected {
                Some(ParseError::Malformed(_)) => totals.malformed += 1,
                Some(ParseError::LimitExceeded(_)) => totals.limit_exceeded += 1,
                Some(ParseError::Unsupported(_)) => totals.unsupported += 1,
                None => totals.rejected_before_parsing += 1,
            }
            if matches!(
                expected,
                Some(ParseError::Malformed(_) | ParseError::LimitExceeded(_))
            ) {
                let repaired = repair_supported_fixture(&name, document.clone());
                assert!(
                    result(&read(repaired)).is_ok(),
                    "repair must make {path} supported"
                );
            }
        }
        assert_eq!(
            serde_json::to_value(flag).unwrap()["filters"],
            document,
            "{path}"
        );
    }
    assert_eq!(
        totals,
        Totals {
            supported: 8,
            valid_but_unsupported: 2,
            malformed: 46,
            limit_exceeded: 1,
            unsupported: 2,
            rejected_before_parsing: 3,
        }
    );
}

fn invalid_fixture_error(name: &str) -> Option<ParseError> {
    use ParseError::{LimitExceeded, Malformed, Unsupported};
    Some(match name {
        "assign_by_not_person" => Malformed("assign_by"),
        "default_value_type_mismatch" | "boolean_null_default" => Malformed("default_value"),
        "empty_seed" | "missing_rollout_seed" | "seed_too_long" => Malformed("seed"),
        "missing_on_rollout_miss" => Malformed("on_rollout_miss"),
        "missing_experiment_paused" => Malformed("paused"),
        "non_uuid_rule_id" => Malformed("rule.id"),
        "null_rule_value"
        | "return_value_type_mismatch"
        | "empty_string_value"
        | "object_value_too_deep"
        | "variant_value_type_mismatch" => Malformed("value"),
        "rollout_percentage_above_maximum" | "rollout_percentage_below_minimum" => {
            Malformed("rollout_percentage")
        }
        "targeted_release_with_rollout_fields"
        | "unknown_rule_field"
        | "experiment_rule_with_experiment_id" => Malformed("rule"),
        "holdout_with_id" => Malformed("holdout"),
        "too_few_variants" => Malformed("variants"),
        "too_many_variants" => LimitExceeded("variants"),
        "variant_key_invalid_characters" => Malformed("variant.key"),
        "unknown_assignment_algorithm" => Malformed("assignment_algorithm"),
        "unknown_config_field" => Malformed("filters"),
        "unknown_property_field" => Malformed("property"),
        "unknown_property_operator"
        | "person_in_operator"
        | "person_not_in_operator"
        | "person_flag_evaluates_to_operator" => Malformed("property.operator"),
        "person_group_type_index" => Malformed("property.group_type_index"),
        "unknown_property_type" => Malformed("property.type"),
        "unknown_rollout_miss_policy" => Malformed("on_rollout_miss"),
        "text_filter_number_value"
        | "text_filter_number_list_item"
        | "text_filter_number_without_operator"
        | "text_filter_object_value"
        | "text_filter_nested_list_item"
        | "text_filter_empty_list"
        | "predicate_null_value"
        | "predicate_without_value"
        | "string_operator_boolean_value"
        | "string_operator_number_value"
        | "multi_operator_string_value"
        | "numeric_operator_boolean_value"
        | "numeric_operator_text_value"
        | "numeric_operator_infinity_value" => Malformed("property.value"),
        "group_experiment_with_assign_by" | "group_percentage_rollout_with_assign_by" => {
            Unsupported("aggregation_group_type_index")
        }
        "unknown_config_version" | "version_boolean" | "version_string" => return None,
        _ => panic!("unclassified released fixture: {name}"),
    })
}

fn repair_supported_fixture(name: &str, mut document: Value) -> Value {
    match name {
        "assign_by_not_person" => document["rules"][0]["assign_by"] = json!("person"),
        "default_value_type_mismatch" | "boolean_null_default" => {
            document["default_value"] = json!(false)
        }
        "empty_seed" | "missing_rollout_seed" | "seed_too_long" => {
            document["rules"][0]["seed"] = json!("example-seed")
        }
        "missing_experiment_paused" => document["rules"][0]["paused"] = json!(false),
        "variant_value_type_mismatch" => {
            document["rules"][0]["variants"][0]["value"] = json!(false)
        }
        "variant_key_invalid_characters" => {
            document["rules"][0]["variants"][0]["key"] = json!("control")
        }
        "too_few_variants" => document["rules"][0]["variants"]
            .as_array_mut()
            .unwrap()
            .push(json!({"key": "test", "weight": 0, "value": true})),
        "too_many_variants" => document["rules"][0]["variants"]
            .as_array_mut()
            .unwrap()
            .truncate(MAX_VARIANTS),
        "experiment_rule_with_experiment_id" => {
            document["rules"][0]
                .as_object_mut()
                .unwrap()
                .remove("experiment_id");
        }
        "holdout_with_id" => {
            document["rules"][0]["holdout"]
                .as_object_mut()
                .unwrap()
                .remove("id");
        }
        "missing_on_rollout_miss" | "unknown_rollout_miss_policy" => {
            document["rules"][0]["on_rollout_miss"] = json!("continue")
        }
        "non_uuid_rule_id" => {
            document["rules"][0]["id"] = json!("11111111-1111-4111-8111-111111111111")
        }
        "null_rule_value" | "return_value_type_mismatch" => {
            document["rules"][0]["value"] = json!(false)
        }
        "empty_string_value" => document["rules"][0]["value"] = json!("compact"),
        "object_value_too_deep" => document["rules"][0]["value"] = json!({}),
        "rollout_percentage_above_maximum" | "rollout_percentage_below_minimum" => {
            document["rules"][0]["rollout_percentage"] = json!(33.33)
        }
        "targeted_release_with_rollout_fields" => {
            for field in [
                "assign_by",
                "assignment_algorithm",
                "on_rollout_miss",
                "rollout_percentage",
                "seed",
            ] {
                document["rules"][0].as_object_mut().unwrap().remove(field);
            }
        }
        "unknown_rule_field" => {
            document["rules"][0]
                .as_object_mut()
                .unwrap()
                .remove("implicit_default");
        }
        "unknown_assignment_algorithm" => {
            document["rules"][0]["assignment_algorithm"] = json!("sha1_60_v1")
        }
        "unknown_config_field" => {
            document.as_object_mut().unwrap().remove("groups");
        }
        "unknown_property_field" => document["rules"][0]["targeting"]["properties"][0]
            .as_object_mut()
            .unwrap()
            .retain(|key, _| ["key", "type", "operator", "value"].contains(&key.as_str())),
        "unknown_property_operator"
        | "person_in_operator"
        | "person_not_in_operator"
        | "person_flag_evaluates_to_operator" => {
            document["rules"][0]["targeting"]["properties"][0]["operator"] = json!("exact")
        }
        "person_group_type_index" => {
            document["rules"][0]["targeting"]["properties"][0]["group_type_index"] = Value::Null
        }
        "unknown_property_type" => {
            document["rules"][0]["targeting"]["properties"][0]["type"] = json!("person")
        }
        "text_filter_number_value"
        | "text_filter_number_without_operator"
        | "text_filter_object_value"
        | "text_filter_empty_list"
        | "predicate_null_value"
        | "predicate_without_value" => {
            document["rules"][0]["targeting"]["properties"][0]["value"] = json!("7")
        }
        "text_filter_number_list_item" | "text_filter_nested_list_item" => {
            document["rules"][0]["targeting"]["properties"][0]["value"][1] = json!("42")
        }
        "string_operator_boolean_value" => {
            document["rules"][0]["targeting"]["properties"][0]["value"] = json!("4")
        }
        "string_operator_number_value" => {
            document["rules"][0]["targeting"]["properties"][0]["value"] = json!("3.0.0")
        }
        "multi_operator_string_value" => {
            document["rules"][0]["targeting"]["properties"][0]["value"] = json!(["4"])
        }
        "numeric_operator_boolean_value"
        | "numeric_operator_text_value"
        | "numeric_operator_infinity_value" => {
            document["rules"][0]["targeting"]["properties"][0]["value"] = json!(7)
        }
        _ => panic!("no focused repair for {name}"),
    }
    document
}

#[test]
fn definitions_filters_use_the_same_parser_without_replacing_the_service_envelope() {
    let fixtures = load("fixtures/wire/definitions.json");
    let mut exercised = BTreeSet::new();
    for case in fixtures["cases"].as_array().unwrap() {
        let mut entry = fixtures["templates"][case["template"].as_str().unwrap()].clone();
        for path in case["remove"].as_array().into_iter().flatten() {
            let (parent, key) = path.as_str().unwrap().rsplit_once('/').unwrap();
            entry
                .pointer_mut(parent)
                .unwrap()
                .as_object_mut()
                .unwrap()
                .remove(key);
        }
        for (path, value) in case["set"].as_object().into_iter().flatten() {
            let (parent, key) = path.rsplit_once('/').unwrap();
            entry
                .pointer_mut(parent)
                .unwrap()
                .as_object_mut()
                .unwrap()
                .insert(key.to_owned(), value.clone());
        }
        // The service reader gets its team identity from the service cache/PG row;
        // the canonical definitions entry can omit it. This is only a test adapter.
        entry["team_id"] = json!(1);
        let decoded = serde_json::from_value::<FeatureFlag>(entry.clone());
        if case["expected"] == "valid" {
            let flag = decoded.unwrap();
            if case["template"] == "v2" {
                assert!(result(&flag).is_ok(), "{}", case["id"]);
            } else {
                assert!(flag.filters.non_v1.is_none());
            }
            assert_eq!(
                flag.version,
                entry
                    .get("version")
                    .and_then(Value::as_i64)
                    .map(|n| n as i32)
            );
        } else if case["expected_failure"]["instance_path"]
            .as_str()
            .unwrap()
            .starts_with("/filters")
        {
            let flag = decoded.unwrap();
            let expected = match case["id"].as_str().unwrap() {
                "definitions.unknown_semantic_field" => Some(ParseError::Malformed("filters")),
                "definitions.unknown_rule_field" => Some(ParseError::Malformed("rule")),
                "definitions.unsupported_rule_type" => Some(ParseError::Malformed("rule_type")),
                "definitions.missing_assignment_seed" => Some(ParseError::Malformed("seed")),
                "definitions.unsupported_version_future"
                | "definitions.unsupported_version_string"
                | "definitions.unsupported_version_boolean"
                | "definitions.unsupported_version_null" => None,
                other => panic!("unclassified definitions defect: {other}"),
            };
            let parsed = flag.filters.non_v1.as_deref().unwrap().parsed_v2.as_ref();
            assert_eq!(
                parsed.map(|r| *r.as_ref().unwrap_err()),
                expected,
                "{}",
                case["id"]
            );
        } else {
            match case["id"].as_str().unwrap() {
                // Service rows default active and allow additional row fields;
                // the canonical definitions schema is stricter at this boundary.
                "definitions.missing_active" => assert!(!decoded.unwrap().active),
                "definitions.unknown_field" => {
                    decoded.unwrap();
                }
                "definitions.v1_wrong_type_version"
                | "definitions.v1_wrong_type_ensure_experience_continuity"
                | "definitions.missing_id"
                | "definitions.missing_key"
                | "definitions.missing_filters" => assert!(decoded.is_err(), "{}", case["id"]),
                other => panic!("unclassified definitions row defect: {other}"),
            }
        }
        assert!(exercised.insert(case["id"].as_str().unwrap()));
    }
    assert_eq!(exercised.len(), 23);
    let mut entry = fixtures["templates"]["v2"].clone();
    entry["filters"] = load("fixtures/config/valid/boolean_targeted_and_percentage_rollout.json");
    entry["team_id"] = json!(1);
    let flag: FeatureFlag = serde_json::from_value(entry.clone()).unwrap();
    assert!(result(&flag).is_ok());
    assert_eq!(
        serde_json::to_value(flag).unwrap()["filters"],
        entry["filters"]
    );
}

#[test]
fn released_schema_and_registry_match_the_parser_contract() {
    let schema = load("schemas/config.schema.json");
    let registry = load("registries/literals.json");
    for (pointer, fields) in [
        ("/properties", CONFIG_FIELDS),
        (
            "/$defs/targetedReleaseRule/properties",
            TARGETED_RELEASE_FIELDS,
        ),
        (
            "/$defs/percentageRolloutRule/properties",
            PERCENTAGE_ROLLOUT_FIELDS,
        ),
        ("/$defs/experimentRule/properties", EXPERIMENT_FIELDS),
        ("/$defs/variant/properties", VARIANT_FIELDS),
        ("/$defs/holdout/properties", HOLDOUT_FIELDS),
        ("/$defs/targeting/properties", TARGETING_FIELDS),
        ("/$defs/propertyFilter/properties", PROPERTY_FIELDS),
    ] {
        let expected: BTreeSet<_> = schema
            .pointer(pointer)
            .unwrap()
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(
            fields.iter().copied().collect::<BTreeSet<_>>(),
            expected,
            "{pointer}"
        );
    }
    assert_eq!(
        MAX_RULES,
        schema["properties"]["rules"]["maxItems"].as_u64().unwrap() as usize
    );
    assert_eq!(
        MAX_PREDICATES,
        schema["$defs"]["targeting"]["properties"]["properties"]["maxItems"]
            .as_u64()
            .unwrap() as usize
    );
    assert_eq!(
        MAX_SEED_LENGTH,
        schema["$defs"]["seed"]["maxLength"].as_u64().unwrap() as usize
    );
    let variants = &schema["$defs"]["experimentRule"]["properties"]["variants"];
    assert_eq!(
        (MIN_VARIANTS, MAX_VARIANTS),
        (
            variants["minItems"].as_u64().unwrap() as usize,
            variants["maxItems"].as_u64().unwrap() as usize
        )
    );

    let entries = load("schemas/definitions_entry.schema.json");
    assert_eq!(
        entries["properties"]["filters"]["oneOf"][0]["properties"]["version"]["const"],
        registry["config_versions"]["v1"]
    );
    assert_eq!(
        entries["properties"]["filters"]["oneOf"][1]["$ref"],
        schema["$id"]
    );
    for version in ["v1", "v2"] {
        let mut document = config();
        document["version"] = registry["config_versions"][version].clone();
        let flag = read(document);
        assert_eq!(flag.filters.non_v1.is_none(), version == "v1");
        if version == "v2" {
            assert!(result(&flag).is_ok());
        }
    }
    let return_types = registry["return_types"].as_array().unwrap();
    let samples = [
        json!(true),
        json!("compact"),
        json!(1.25),
        json!({"layout": "compact"}),
    ];
    assert_eq!(return_types.len(), samples.len());
    for (entry, value) in return_types.iter().zip(samples) {
        let mut document = config();
        document["return_type"] = entry["value"].clone();
        if entry["value"] != "boolean" {
            document["default_value"] = Value::Null;
        }
        document["rules"][0]["value"] = value;
        assert!(result(&read(document)).is_ok(), "{entry}");
    }
    for entry in registry["rule_types"].as_array().unwrap() {
        let mut document = config();
        document["rules"][0]["rule_type"] = entry["value"].clone();
        let rule = document["rules"][0].as_object_mut().unwrap();
        match entry["value"].as_str().unwrap() {
            "targeted_release" => {
                rule.retain(|key, _| TARGETED_RELEASE_FIELDS.contains(&key.as_str()))
            }
            "experiment" => {
                rule.remove("value");
                rule.insert("paused".to_owned(), json!(false));
                rule.insert(
                    "variants".to_owned(),
                    json!([{"key": "control", "weight": 50, "value": false}, {"key": "test", "weight": 50, "value": true}]),
                );
            }
            _ => {}
        }
        assert!(result(&read(document)).is_ok(), "{entry}");
    }
    for (registry_field, rule_field) in [
        ("assignment_algorithms", "assignment_algorithm"),
        ("assignment_targets", "assign_by"),
        ("rollout_miss_policies", "on_rollout_miss"),
    ] {
        for literal in registry[registry_field].as_array().unwrap() {
            let mut document = config();
            document["rules"][0][rule_field] = literal.clone();
            assert!(
                result(&read(document)).is_ok(),
                "{registry_field}: {literal}"
            );
        }
    }
    for prop_type in registry["property_types"].as_array().unwrap() {
        let mut document = config();
        document["rules"][0]["targeting"]["properties"] =
            json!([{"key": "example", "type": prop_type, "value": "example"}]);
        let flag = read(document);
        if prop_type == "person" {
            assert!(result(&flag).is_ok());
        } else {
            assert_eq!(
                result(&flag).as_ref().unwrap_err(),
                &ParseError::Unsupported("property.type")
            );
        }
    }
    let operators = person_property_cases();
    let tested: BTreeSet<_> = operators
        .iter()
        .map(|(operator, _)| *operator)
        .chain(["in", "not_in", "flag_evaluates_to"])
        .collect();
    let released: BTreeSet<_> = registry["property_operators"]
        .as_array()
        .unwrap()
        .iter()
        .map(|operator| operator.as_str().unwrap())
        .collect();
    assert_eq!(tested, released);
    for operator in ["in", "not_in", "flag_evaluates_to"] {
        let mut document = config();
        document["rules"][0]["targeting"]["properties"] =
            json!([{"key": "example", "type": "person", "operator": operator}]);
        assert_eq!(
            result(&read(document)).as_ref().unwrap_err(),
            &ParseError::Malformed("property.operator")
        );
    }
}
