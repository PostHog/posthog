//! Reads the customer analytics account custom property values that flag conditions filter on.
//!
//! The values live in the main database, in tables that `products/customer_analytics` owns, so
//! the query runs on the non-persons pool. A schema change to `Account` or `CustomPropertyValue`
//! must keep `ACCOUNT_VALUES_QUERY` working.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use tokio::time::Instant;

use chrono::{DateTime, SecondsFormat, Utc};
use common_database::PostgresReader;
use common_types::TeamId;
use serde_json::{Number, Value};
use tracing::error;
use uuid::Uuid;

use crate::api::errors::FlagError;
use crate::database::{get_connection_with_metrics, pool_names};
use crate::flags::flag_group_type_mapping::GroupTypeIndex;
use crate::handler::with_canonical_log;
use crate::metrics::consts::{FLAG_ACCOUNT_FETCH_COUNTER, FLAG_ACCOUNT_QUERY_TIME};
use crate::utils::deadline::before_deadline;

// Django saves these rows under the parent team when the request's team has one (`RootTeamMixin`),
// so the query reads them under that canonical team.
// The account subquery reads the unique `(team_id, external_id)` index, so it returns at most one
// row. Binding `account_id` lets the value lookup use the `(team_id, account_id, definition_id)`
// index. Soft-deleted rows are superseded values, so only the active row of each definition counts.
const ACCOUNT_VALUES_QUERY: &str = r#"
    WITH canonical_team AS (
        SELECT COALESCE(t.parent_team_id, t.id) AS id FROM posthog_team t WHERE t.id = $1
    )
    SELECT v.definition_id, v.value_str, v.value_bool, v.value_num, v.value_datetime
    FROM customer_analytics_custompropertyvalue v
    WHERE v.team_id = (SELECT id FROM canonical_team)
        AND NOT v.is_deleted
        AND v.account_id = (
            SELECT a.id FROM customer_analytics_account a
            WHERE a.team_id = (SELECT id FROM canonical_team) AND a.external_id = $2
        )
        AND v.definition_id = ANY($3::uuid[])
"#;

/// One account to read: the request's group key for the account group type, and the property
/// definitions that the evaluated flags filter on.
#[derive(Debug, PartialEq, Eq)]
pub struct AccountFetch {
    pub group_type_index: GroupTypeIndex,
    pub external_id: String,
    pub definition_ids: Vec<Uuid>,
}

impl AccountFetch {
    /// Groups the `(group type index, definition id)` pairs of the evaluated flags into one fetch
    /// per group type. `group_key` gives the request's key for a group type index, and an index
    /// without a key gets no fetch. Its conditions are skipped because the request has no group
    /// to evaluate. A key that is not a canonical UUID gets no row, so its filter reads as unset.
    /// Canonical means lowercase and hyphenated, the form the fetched map uses as its key.
    pub fn plan(
        keys: impl IntoIterator<Item = (GroupTypeIndex, String)>,
        group_key: impl Fn(GroupTypeIndex) -> Option<String>,
    ) -> Vec<AccountFetch> {
        let mut definition_ids: BTreeMap<GroupTypeIndex, BTreeSet<Uuid>> = BTreeMap::new();
        for (group_type_index, key) in keys {
            let ids = definition_ids.entry(group_type_index).or_default();
            let canonical_id = Uuid::parse_str(&key)
                .ok()
                .filter(|id| id.to_string() == key);
            ids.extend(canonical_id);
        }
        definition_ids
            .into_iter()
            .filter_map(|(group_type_index, ids)| {
                Some(AccountFetch {
                    group_type_index,
                    external_id: group_key(group_type_index)?,
                    definition_ids: ids.into_iter().collect(),
                })
            })
            .collect()
    }
}

#[derive(sqlx::FromRow)]
struct StoredValue {
    definition_id: Uuid,
    value_str: Option<String>,
    value_bool: Option<bool>,
    value_num: Option<f64>,
    value_datetime: Option<DateTime<Utc>>,
}

impl StoredValue {
    /// The value as flag matching compares it. A row holds exactly one non-null column, but a past
    /// row can hold the column of an older data type, so the definition's current type is not
    /// read. An integral number becomes a JSON integer, because matching compares the string form
    /// and `100.0` must equal a filter value of `100`. A datetime becomes an RFC 3339 UTC string,
    /// which the date operators parse with its offset.
    fn into_json(self) -> Option<Value> {
        if let Some(value) = self.value_str {
            return Some(Value::String(value));
        }
        if let Some(value) = self.value_bool {
            return Some(Value::Bool(value));
        }
        if let Some(value) = self.value_num {
            return number_to_json(value);
        }
        self.value_datetime
            .map(|value| Value::String(value.to_rfc3339_opts(SecondsFormat::AutoSi, true)))
    }
}

fn number_to_json(value: f64) -> Option<Value> {
    // `i64::MAX as f64` rounds up to 2^63, so the upper bound must be exclusive.
    let is_integral_i64 =
        value.fract() == 0.0 && value >= i64::MIN as f64 && value < i64::MAX as f64;
    if is_integral_i64 {
        return Some(Value::Number(Number::from(value as i64)));
    }
    Number::from_f64(value).map(Value::Number)
}

pub type AccountProperties = HashMap<GroupTypeIndex, HashMap<String, Value>>;

/// The account fetch of one request. `None` when no evaluated flag reads an account that the
/// request has a key for. When `enabled` is false, the fetch fails without a query. The fetch
/// fails at `deadline`, the persons DB deadline of the request, because the request waits for
/// this fetch and the persons DB work together. `statement_timeout` cannot stop a wait on a
/// broken connection.
pub async fn fetch_for_request(
    enabled: bool,
    reader: PostgresReader,
    team_id: TeamId,
    fetches: Vec<AccountFetch>,
    deadline: Option<Instant>,
) -> Option<Result<AccountProperties, FlagError>> {
    if fetches.is_empty() {
        return None;
    }
    let (outcome, result) = if enabled {
        let result = before_deadline(
            deadline,
            fetch_account_custom_properties(reader, team_id, fetches),
            FlagError::account_query_deadline,
        )
        .await;
        if let Err(error) = &result {
            error!("Error fetching account properties for team {team_id}: {error:?}");
        }
        (if result.is_ok() { "success" } else { "error" }, result)
    } else {
        (
            "disabled",
            Err(FlagError::account_property_fetch_disabled()),
        )
    };
    metrics::counter!(FLAG_ACCOUNT_FETCH_COUNTER, "outcome" => outcome).increment(1);
    Some(result)
}

/// Reads the values of every fetch on one connection. Each account's map holds the definitions
/// it has a value for, keyed by the definition id. An account without a row, or without values,
/// gets an empty map, because both mean that its properties are unset.
async fn fetch_account_custom_properties(
    reader: PostgresReader,
    team_id: TeamId,
    fetches: Vec<AccountFetch>,
) -> Result<AccountProperties, FlagError> {
    let mut conn = get_connection_with_metrics(
        &reader,
        pool_names::NON_PERSONS_READER,
        "fetch_account_properties",
    )
    .await?;

    let mut properties = HashMap::new();
    for fetch in fetches {
        if fetch.definition_ids.is_empty() {
            properties.insert(fetch.group_type_index, HashMap::new());
            continue;
        }
        let started = Instant::now();
        let rows = sqlx::query_as::<_, StoredValue>(ACCOUNT_VALUES_QUERY)
            .bind(team_id)
            .bind(&fetch.external_id)
            .bind(&fetch.definition_ids)
            .fetch_all(&mut *conn)
            .await;
        let duration = started.elapsed();
        with_canonical_log(|log| {
            log.account_queries += 1;
            log.account_query_time_ms += duration.as_millis() as u64;
        });
        let outcome = match &rows {
            Ok(rows) if rows.is_empty() => "empty",
            Ok(_) => "found",
            Err(_) => "error",
        };
        metrics::histogram!(FLAG_ACCOUNT_QUERY_TIME, "outcome" => outcome)
            .record(duration.as_secs_f64() * 1000.0);

        let values = rows?
            .into_iter()
            .filter_map(|row| {
                let key = row.definition_id.to_string();
                Some((key, row.into_json()?))
            })
            .collect();
        properties.insert(fetch.group_type_index, values);
    }
    Ok(properties)
}

#[cfg(test)]
mod tests {
    use chrono::TimeZone;
    use rstest::rstest;
    use serde_json::json;

    use super::*;
    use crate::utils::test_utils::TestContext;

    fn stored(
        value_str: Option<&str>,
        value_bool: Option<bool>,
        value_num: Option<f64>,
        value_datetime: Option<DateTime<Utc>>,
    ) -> StoredValue {
        StoredValue {
            definition_id: Uuid::nil(),
            value_str: value_str.map(str::to_string),
            value_bool,
            value_num,
            value_datetime,
        }
    }

    #[rstest]
    #[case::string(stored(Some("pro"), None, None, None), Some(json!("pro")))]
    #[case::boolean(stored(None, Some(false), None, None), Some(json!(false)))]
    #[case::integral_number_is_an_integer(stored(None, None, Some(100.0), None), Some(json!(100)))]
    #[case::negative_integral_number(stored(None, None, Some(-3.0), None), Some(json!(-3)))]
    #[case::fractional_number(stored(None, None, Some(99.5), None), Some(json!(99.5)))]
    #[case::number_past_i64_stays_a_float(stored(None, None, Some(1e19), None), Some(json!(1e19)))]
    #[case::datetime_is_rfc3339_utc(
        stored(None, None, None, Some(Utc.with_ymd_and_hms(2026, 3, 4, 5, 6, 7).unwrap())),
        Some(json!("2026-03-04T05:06:07Z"))
    )]
    #[case::no_value(stored(None, None, None, None), None)]
    fn stored_value_maps_to_the_json_that_matching_compares(
        #[case] row: StoredValue,
        #[case] expected: Option<Value>,
    ) {
        assert_eq!(row.into_json(), expected);
    }

    #[test]
    fn plan_reads_one_account_per_group_type_with_a_request_key() {
        let plan_id = "0190d1b6-4b9c-7c3e-9d2f-1a2b3c4d5e6f";
        let seats_id = "0190d1b6-4b9c-7c3e-9d2f-1a2b3c4d5e70";
        let fetches = AccountFetch::plan(
            [
                (1, plan_id.to_string()),
                (1, seats_id.to_string()),
                (1, plan_id.to_string()),
                (1, "not-a-uuid".to_string()),
                (1, plan_id.to_uppercase()),
                (2, plan_id.to_string()),
                (3, "not-a-uuid".to_string()),
            ],
            |index| (index != 2).then(|| format!("key-{index}")),
        );
        assert_eq!(
            fetches,
            vec![
                AccountFetch {
                    group_type_index: 1,
                    external_id: "key-1".to_string(),
                    definition_ids: vec![
                        Uuid::parse_str(plan_id).unwrap(),
                        Uuid::parse_str(seats_id).unwrap()
                    ],
                },
                // Still fetched, so that its filters read as unset instead of failing closed.
                AccountFetch {
                    group_type_index: 3,
                    external_id: "key-3".to_string(),
                    definition_ids: vec![],
                },
            ]
        );
    }

    fn one_fetch(external_id: &str, definition_id: Uuid) -> Vec<AccountFetch> {
        vec![AccountFetch {
            group_type_index: 0,
            external_id: external_id.to_string(),
            definition_ids: vec![definition_id],
        }]
    }

    #[tokio::test]
    async fn fetch_for_a_child_team_reads_the_values_saved_under_its_parent() {
        let context = TestContext::new(None).await;
        let parent = context.insert_new_team(None).await.unwrap();
        let child = context.insert_new_team(None).await.unwrap();
        let mut conn = context.get_non_persons_connection().await.unwrap();
        sqlx::query("UPDATE posthog_team SET parent_team_id = $1 WHERE id = $2")
            .bind(parent.id)
            .bind(child.id)
            .execute(&mut *conn)
            .await
            .unwrap();
        let definition_id = context
            .insert_account_custom_property(parent.id, "acme", json!("pro"), false)
            .await
            .unwrap();

        let properties = fetch_account_custom_properties(
            context.non_persons_reader.clone(),
            child.id,
            one_fetch("acme", definition_id),
        )
        .await
        .unwrap();

        assert_eq!(
            properties[&0].get(&definition_id.to_string()),
            Some(&json!("pro"))
        );
    }

    #[tokio::test]
    async fn fetch_for_request_fails_at_the_deadline() {
        let context = TestContext::new(None).await;
        let team = context.insert_new_team(None).await.unwrap();
        let definition_id = context
            .insert_account_custom_property(team.id, "acme", json!("pro"), false)
            .await
            .unwrap();

        let result = fetch_for_request(
            true,
            context.non_persons_reader.clone(),
            team.id,
            one_fetch("acme", definition_id),
            Some(Instant::now()),
        )
        .await;

        assert!(
            matches!(result, Some(Err(FlagError::TimeoutError(Some(ref t)))) if t == "account_query_deadline"),
            "{result:?}"
        );
    }
}
