use std::collections::HashMap;
use std::path::PathBuf;

use feature_flags::flags::config_v2::Config;
use feature_flags::flags::evaluate_v2::{
    Evaluation, EvaluationContext, EvaluationError, MatchedRule, PersonProperties,
};
use feature_flags::flags::flag_models::FeatureFlag;
use serde_json::{json, Value};

pub fn root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/rules_v2_contract")
}

pub fn load(path: &str) -> Value {
    serde_json::from_slice(&std::fs::read(root().join(path)).unwrap()).unwrap()
}

pub fn cases() -> Vec<Value> {
    let mut cases = load("corpus/v2_boolean_evaluation.json")["cases"]
        .as_array()
        .unwrap()
        .clone();
    // Contract 12.0.0 stores this text predicate's value as the string "7", with the same expected
    // match, and makes the number malformed. Remove this when that release is vendored.
    for case in &mut cases {
        if case["id"] == "v2_boolean.property.exact_scalar" {
            case["config"]["rules"][0]["targeting"]["properties"][0]["value"] = json!("7");
        }
    }
    cases
}

pub fn value_cases() -> Vec<Value> {
    load("corpus/v2_value_evaluation.json")["cases"]
        .as_array()
        .unwrap()
        .clone()
}

/// Expands each case to the shape of the other corpora: `defaults.flag`, `defaults.context`
/// overlaid with the case's own context fields, and the `legacy` rendering of its value.
pub fn experiment_cases() -> Vec<Value> {
    let corpus = load("corpus/v2_experiment_evaluation.json");
    let defaults = &corpus["defaults"];
    let mut cases = corpus["cases"].as_array().unwrap().clone();
    for case in &mut cases {
        let mut context = defaults["context"].clone();
        for (field, value) in case["context"].as_object().into_iter().flatten() {
            context[field] = value.clone();
        }
        case["flag"] = defaults["flag"].clone();
        case["context"] = context;
        case["legacy"] = legacy(&case["expected"]["value"]);
    }
    cases
}

/// The typed value corpus's legacy rendering table; a failure has no value and renders as null.
pub fn legacy(value: &Value) -> Value {
    match value {
        Value::Null | Value::Bool(false) => {
            json!({"enabled": false, "variant": null, "value": false, "payload": null})
        }
        Value::Bool(true) => {
            json!({"enabled": true, "variant": null, "value": true, "payload": null})
        }
        Value::String(_) => {
            json!({"enabled": true, "variant": value, "value": value, "payload": null})
        }
        _ => json!({"enabled": true, "variant": null, "value": true, "payload": value}),
    }
}

pub fn read(case: &Value) -> FeatureFlag {
    serde_json::from_value(json!({
        "id": 1, "team_id": 1, "key": case["flag"]["key"], "name": case["flag"]["name"],
        "active": case["flag"]["active"], "deleted": case["flag"]["deleted"], "filters": case["config"]
    })).unwrap()
}

pub fn config(flag: &FeatureFlag) -> &Config {
    flag.filters
        .non_v1
        .as_ref()
        .unwrap()
        .parsed_v2
        .as_ref()
        .unwrap()
        .as_ref()
        .unwrap()
}

pub fn properties(case: &Value) -> HashMap<String, Value> {
    serde_json::from_value(case["context"]["properties"].clone()).unwrap_or_default()
}

pub fn context<'a>(
    case: &'a Value,
    properties: &'a HashMap<String, Value>,
) -> EvaluationContext<'a> {
    let input = &case["context"];
    EvaluationContext {
        person_identifier: input["identifier"].as_str().unwrap(),
        properties: if input["properties"].is_null() {
            PersonProperties::Unavailable
        } else if input["properties_complete"].as_bool().unwrap() {
            PersonProperties::Complete(properties)
        } else {
            PersonProperties::Partial(properties)
        },
        timezone: input["timezone"].as_str().unwrap().parse().unwrap(),
        use_explicit_exact_matching: input["explicit_exact_matching"].as_bool().unwrap(),
        now: input["now"].as_str().unwrap().parse().unwrap(),
    }
}

fn rule_json(rule: MatchedRule) -> Value {
    json!({"id": rule.id.to_string(), "index": rule.index, "rule_type": rule.kind.as_str()})
}

pub fn result_json(result: Result<Evaluation, EvaluationError>) -> Value {
    match result {
        Ok(evaluation) => {
            let mut json = json!({"status": "success", "value": evaluation.value(), "reason": evaluation.code()});
            if let Some(rule) = evaluation.rule() {
                json["rule"] = rule_json(rule);
            }
            if let Some(variant) = evaluation.variant_key() {
                json["variant"] = json!(variant);
            }
            json
        }
        Err(error) => json!({"status":"error","error": match error {
            EvaluationError::MissingContext => "missing_context", EvaluationError::InvalidProperty => "invalid_property",
            EvaluationError::InvalidRegex => "invalid_regex", EvaluationError::Hash => "hash",
        }}),
    }
}
