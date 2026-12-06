//! Django gates realtime turn-ons and backfill runs on `structural_exclusion`, a Python mirror of
//! `classify`, which runs this same fixture. A rule one side changes alone fails one of the two.

use std::fs;
use std::path::Path;

use chrono_tz::UTC;
use cohort_core::{CohortId, TeamFiltersBuilder, TeamId};
use serde_json::Value;

const TEAM: TeamId = TeamId(1);
const COHORT_UNDER_TEST: CohortId = CohortId(1);
const PARSE_ERROR: &str = "parse_error";

fn cases() -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../products/cohorts/backend/parity/test/fixtures/eligibility_golden.json");
    let text = fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("the golden vectors are not readable at {path:?}: {error}"));
    let fixture: Value = serde_json::from_str(&text).expect("the golden vectors are valid JSON");
    fixture["cases"]
        .as_array()
        .expect("the golden vectors hold a `cases` array")
        .clone()
}

fn class_of(case: &Value) -> String {
    let mut cohorts = vec![(COHORT_UNDER_TEST, &case["filters"])];
    if let Some(extra) = case.get("extra_cohorts").and_then(Value::as_object) {
        for (id, filters) in extra {
            let id: i32 = id.parse().expect("an extra cohort id is an integer");
            cohorts.push((CohortId(id), filters));
        }
    }
    let cascade_enabled = case
        .get("cascade_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);

    let mut builder = TeamFiltersBuilder::default();
    let mut parsed = false;
    for (id, filters) in cohorts {
        let added = builder.add_cohort(id, TEAM, filters).is_ok();
        if id == COHORT_UNDER_TEST {
            parsed = added;
        }
    }
    if !parsed {
        return PARSE_ERROR.to_string();
    }
    builder
        .freeze_with(UTC, cascade_enabled)
        .eligibility
        .get(&COHORT_UNDER_TEST)
        .expect("a parsed cohort has an eligibility class")
        .metric_class()
        .to_string()
}

#[test]
fn every_golden_vector_gets_the_class_the_python_mirror_expects() {
    let cases = cases();
    assert!(!cases.is_empty(), "the golden vectors hold no cases");

    let mismatches: Vec<String> = cases
        .iter()
        .filter_map(|case| {
            let expected = case["expected"]
                .as_str()
                .expect("a case has an expected class");
            let actual = class_of(case);
            (actual != expected).then(|| {
                format!(
                    "{}: expected {expected}, got {actual}",
                    case["name"].as_str().unwrap_or("<unnamed>")
                )
            })
        })
        .collect();

    assert!(
        mismatches.is_empty(),
        "the Rust classifier and the Python mirror disagree:\n{}",
        mismatches.join("\n")
    );
}
