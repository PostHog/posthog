use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use personhog_proto::personhog::types::v1::ConsistencyLevel;

use crate::cli::ConsistencyArgs;
use crate::client::HarnessClient;
use crate::pool::TargetPool;
use crate::report::{print_report, ConsistencyViolation};
use crate::state::PersonState;
use crate::stats::StatsCollector;
use crate::traffic_metrics;

pub async fn run(args: ConsistencyArgs) -> Result<()> {
    let client = HarnessClient::connect(&args.router_url).await?;
    let person_ids = Arc::new(args.person_ids.clone());

    println!(
        "Running consistency test: {} persons, {} workers, {} iterations each",
        person_ids.len(),
        args.concurrency,
        args.iterations
    );

    let collector = Arc::new(StatsCollector::new());
    let violations = Arc::new(tokio::sync::Mutex::new(Vec::<ConsistencyViolation>::new()));
    let violation_count = Arc::new(AtomicU64::new(0));

    let mut handles = Vec::new();
    for worker_id in 0..args.concurrency {
        let client = client.clone();
        let collector = collector.clone();
        let violations = violations.clone();
        let violation_count = violation_count.clone();
        let person_ids = person_ids.clone();
        let team_id = args.team_id;
        let iterations = args.iterations;
        let read_delay = args.read_delay;

        handles.push(tokio::spawn(async move {
            for i in 0..iterations {
                let person_id = person_ids[(worker_id + i as usize) % person_ids.len()];
                let marker = uuid::Uuid::new_v4().to_string();
                let key = format!("harness_consistency_{marker}");

                let write_start = Instant::now();
                let write_result = client
                    .update_properties(
                        team_id,
                        person_id,
                        serde_json::json!({ &key: &marker }),
                        serde_json::json!({}),
                        vec![],
                    )
                    .await;

                match write_result {
                    Ok(resp) => {
                        collector.writes.record_success(write_start.elapsed());
                        if resp.person.is_none() {
                            // The response contract is that updates return
                            // the updated person; a bare ack is a violation,
                            // not a skip.
                            violation_count.fetch_add(1, Ordering::Relaxed);
                            let mut v = violations.lock().await;
                            if v.len() < 100 {
                                v.push(ConsistencyViolation {
                                    person_id,
                                    key: "__ack_missing_person".to_string(),
                                    expected: serde_json::json!(
                                        "update response carries the person"
                                    ),
                                    actual: serde_json::Value::Null,
                                });
                            }
                            continue;
                        }
                    }
                    Err(e) => {
                        collector.writes.record_failure();
                        tracing::warn!(person_id, error = %e, "consistency write failed");
                        continue;
                    }
                }

                if !read_delay.is_zero() {
                    tokio::time::sleep(read_delay).await;
                }

                let read_start = Instant::now();
                match client
                    .get_person(team_id, person_id, ConsistencyLevel::Strong)
                    .await
                {
                    Ok(Some(person)) => {
                        collector.reads.record_success(read_start.elapsed());
                        let props: serde_json::Value = if person.properties.is_empty() {
                            serde_json::json!({})
                        } else {
                            match serde_json::from_slice(&person.properties) {
                                Ok(v) => v,
                                Err(e) => {
                                    tracing::warn!(
                                        person_id,
                                        error = %e,
                                        "failed to parse properties"
                                    );
                                    continue;
                                }
                            }
                        };

                        let actual = props.get(&key);
                        let expected = serde_json::Value::String(marker.clone());
                        if actual != Some(&expected) {
                            violation_count.fetch_add(1, Ordering::Relaxed);
                            let mut v = violations.lock().await;
                            if v.len() < 100 {
                                v.push(ConsistencyViolation {
                                    person_id,
                                    key: key.clone(),
                                    expected,
                                    actual: actual.cloned().unwrap_or(serde_json::Value::Null),
                                });
                            }
                        }
                    }
                    Ok(None) => {
                        collector.reads.record_failure();
                        tracing::warn!(person_id, "person not found during read-back");
                    }
                    Err(e) => {
                        collector.reads.record_failure();
                        tracing::warn!(person_id, error = %e, "consistency read failed");
                    }
                }
            }
        }));
    }

    for handle in handles {
        handle.await?;
    }

    let final_violations = violations.lock().await;
    print_report(
        "consistency",
        &collector,
        args.team_id,
        person_ids.len(),
        &final_violations,
    );

    let total_violations = violation_count.load(Ordering::Relaxed);
    if total_violations > 0 {
        bail!("{total_violations} consistency violations detected");
    }
    Ok(())
}

/// Read-your-write probers for the gate: each prober repeatedly writes a
/// unique key and immediately strong-reads it back until the deadline.
/// They run alongside the blast traffic, so recency is asserted *during*
/// chaos windows — a transient staleness window that has healed by the
/// end of the run is invisible to the end-of-run verification but trips a
/// prober on the very next read.
///
/// Probed writes are journaled like any other ack, so the end-of-run
/// checks cover their durability too. The mid-run assertion checks only
/// the prober's own key: concurrent blast acks race the journal, so
/// comparing a live read against the full journal would flag phantom
/// violations. A failed read is likewise not a recency violation — reads
/// legitimately fail while a killed owner's partitions are in limbo, and
/// end-of-run verification owns readability.
/// A follower may trail the changelog by its staleness threshold, so the acked write is
/// read back only after `within`. From then on the read must show it, whether a follower
/// answers or Postgres does for a follower that cannot. A failed read is not a violation,
/// the same as a failed strong read.
async fn followed_read_shows(
    client: HarnessClient,
    state: PersonState,
    team_id: i64,
    person_id: i64,
    key: String,
    marker: String,
    within: Duration,
) -> Vec<ConsistencyViolation> {
    tokio::time::sleep(within).await;
    let reads = [
        (
            "get_person",
            client
                .get_person(team_id, person_id, ConsistencyLevel::Eventual)
                .await,
        ),
        (
            "flag_context",
            client
                .followed_person_in_flag_context(team_id, person_id)
                .await,
        ),
    ];
    if state.is_merge_pending_or_merged(person_id).await {
        return Vec::new();
    }
    let expected = serde_json::Value::String(marker);
    reads
        .into_iter()
        .filter_map(|(call, read)| {
            let person = read.ok()?;
            let props: serde_json::Value = person
                .as_ref()
                .and_then(|person| serde_json::from_slice(&person.properties).ok())
                .unwrap_or_else(|| serde_json::json!({}));
            let actual = props.get(&key);
            (actual != Some(&expected)).then(|| ConsistencyViolation {
                person_id,
                key: format!("__stale_followed_read:{call}:{key}"),
                expected: expected.clone(),
                actual: actual.cloned().unwrap_or(serde_json::Value::Null),
            })
        })
        .collect()
}

/// What reading an acked probe write back through a follower is held to.
#[derive(Clone)]
pub enum FollowedReads {
    /// The read goes through the prober's own router, and from this long after the ack it
    /// must show the write, whether a follower answers or Postgres does.
    ShownWithin(Duration),
    /// The read goes through another router this long after the ack and is counted by who
    /// answered. Only a follower confirmed current since the ack must show the write, so
    /// the rule holds while pods are being killed and followers rebuild.
    Observed {
        client: HarnessClient,
        after: Duration,
    },
}

/// The age arrives in whole milliseconds, so it may be this much less than the true age.
const FOLLOWER_AGE_RESOLUTION: Duration = Duration::from_millis(1);

/// Whether a follower's answer must hold a write acked at `acked_at`. The follower was last
/// confirmed current `follower_age` before it answered a read sent at `asked_at`, so it was
/// confirmed no earlier than `asked_at - follower_age`. A write is acked after its changelog
/// transaction commits, so a confirmation later than the ack covers it.
fn confirmed_since_ack(acked_at: Instant, asked_at: Instant, follower_age: Duration) -> bool {
    asked_at
        .checked_sub(follower_age + FOLLOWER_AGE_RESOLUTION)
        .is_some_and(|confirmed_no_earlier_than| confirmed_no_earlier_than > acked_at)
}

#[allow(clippy::too_many_arguments)]
async fn follower_shows_what_it_confirmed(
    client: HarnessClient,
    state: PersonState,
    team_id: i64,
    person_id: i64,
    key: String,
    marker: String,
    acked_at: Instant,
    after: Duration,
) -> Vec<ConsistencyViolation> {
    tokio::time::sleep(after).await;
    let asked_at = Instant::now();
    let followed = match client.followed_flag_context(team_id, person_id).await {
        Ok(followed) => followed,
        Err(e) => {
            traffic_metrics::record_followed_read_failed(traffic_metrics::status_reason(&e));
            return Vec::new();
        }
    };
    let props: serde_json::Value = followed
        .person
        .as_ref()
        .and_then(|person| serde_json::from_slice(&person.properties).ok())
        .unwrap_or_else(|| serde_json::json!({}));
    let expected = serde_json::Value::String(marker);
    let actual = props.get(&key);
    let shows_write = actual == Some(&expected);
    let answered_by = match followed.follower_age {
        Some(age) => {
            traffic_metrics::record_follower_age(age);
            traffic_metrics::ANSWERED_BY_FOLLOWER
        }
        None => traffic_metrics::ANSWERED_BY_POSTGRES,
    };
    traffic_metrics::record_followed_read(answered_by, shows_write, asked_at.elapsed());

    let must_show = followed
        .follower_age
        .is_some_and(|age| confirmed_since_ack(acked_at, asked_at, age));
    if shows_write || !must_show || state.is_merge_pending_or_merged(person_id).await {
        return Vec::new();
    }
    vec![ConsistencyViolation {
        person_id,
        key: format!("{}{key}", traffic_metrics::FOLLOWER_MISSED_WRITE),
        expected,
        actual: actual.cloned().unwrap_or(serde_json::Value::Null),
    }]
}

#[allow(clippy::too_many_arguments)]
pub async fn run_probers(
    client: &HarnessClient,
    team_id: i64,
    person_ids: Arc<TargetPool>,
    probers: usize,
    duration: Duration,
    collector: &Arc<StatsCollector>,
    state: &PersonState,
    stop: Arc<AtomicBool>,
    followed: Option<FollowedReads>,
) -> Result<Vec<ConsistencyViolation>> {
    let deadline = Instant::now() + duration;

    let mut handles = Vec::new();
    for worker_id in 0..probers {
        let client = client.clone();
        let collector = collector.clone();
        let state = state.clone();
        let person_ids = person_ids.clone();
        let stop = stop.clone();
        let followed = followed.clone();

        handles.push(tokio::spawn(async move {
            let mut violations = Vec::new();
            let mut followed_checks = Vec::new();
            let mut iteration: usize = 0;

            while Instant::now() < deadline && !stop.load(Ordering::Relaxed) {
                let Some(person_id) = person_ids.pick_nth(worker_id + iteration) else {
                    break;
                };
                iteration += 1;
                let marker = uuid::Uuid::new_v4().to_string();
                let key = format!("harness_probe_{worker_id}_{iteration}");

                let write_start = Instant::now();
                let response = match client
                    .update_properties(
                        team_id,
                        person_id,
                        serde_json::json!({ &key: &marker }),
                        serde_json::json!({}),
                        vec![],
                    )
                    .await
                {
                    Ok(response) => {
                        collector.writes.record_success(write_start.elapsed());
                        traffic_metrics::record_write_ok(
                            traffic_metrics::LANE_PROBER,
                            write_start.elapsed(),
                        );
                        response
                    }
                    Err(e) => {
                        if super::blast::is_lifecycle_rejection(&e) {
                            collector.writes.record_lifecycle_rejection();
                            continue;
                        }
                        collector.writes.record_failure();
                        traffic_metrics::record_write_failed(traffic_metrics::LANE_PROBER, &e);
                        tracing::warn!(person_id, error = %e, "probe write failed");
                        continue;
                    }
                };
                let acked_at = Instant::now();
                let mut written = HashMap::new();
                written.insert(key.clone(), serde_json::Value::String(marker.clone()));
                match response.person {
                    Some(person) if response.updated => {
                        state.record_write(person_id, person.version, written).await;
                    }
                    // A no-change ack (an at-least-once replay whose first
                    // application landed) echoes a version owned by some
                    // other write — assert the keys, claim no version.
                    Some(_) => state.record_write_no_change(person_id, written).await,
                    None => {
                        // Already flagged as a violation by the journal; the
                        // keys still get end-of-run verification.
                        state.record_ack_anomaly(person_id, written).await;
                        continue;
                    }
                }

                match &followed {
                    Some(FollowedReads::ShownWithin(within)) => {
                        followed_checks.push(tokio::spawn(followed_read_shows(
                            client.clone(),
                            state.clone(),
                            team_id,
                            person_id,
                            key.clone(),
                            marker.clone(),
                            *within,
                        )));
                    }
                    Some(FollowedReads::Observed {
                        client: follower_router,
                        after,
                    }) => {
                        followed_checks.push(tokio::spawn(follower_shows_what_it_confirmed(
                            follower_router.clone(),
                            state.clone(),
                            team_id,
                            person_id,
                            key.clone(),
                            marker.clone(),
                            acked_at,
                            *after,
                        )));
                    }
                    None => {}
                }

                let read_start = Instant::now();
                match client
                    .get_person(team_id, person_id, ConsistencyLevel::Strong)
                    .await
                {
                    Ok(Some(person)) => {
                        collector.reads.record_success(read_start.elapsed());
                        traffic_metrics::record_read_ok(
                            traffic_metrics::LANE_PROBER,
                            read_start.elapsed(),
                        );
                        let props: serde_json::Value = serde_json::from_slice(&person.properties)
                            .unwrap_or_else(|_| serde_json::json!({}));
                        let expected = serde_json::Value::String(marker);
                        let actual = props.get(&key);
                        if actual != Some(&expected) {
                            violations.push(ConsistencyViolation {
                                person_id,
                                key,
                                expected,
                                actual: actual.cloned().unwrap_or(serde_json::Value::Null),
                            });
                        }
                    }
                    Ok(None) => {
                        // A served read that cannot see a person with an
                        // acked write is a violation, not an availability
                        // blip. The exception is a merged person: its
                        // writes folded into the survivor, and end-of-run
                        // verification asserts them there.
                        if state.is_merge_pending_or_merged(person_id).await {
                            collector.reads.record_success(read_start.elapsed());
                            continue;
                        }
                        collector.reads.record_failure();
                        traffic_metrics::record_read_failed(
                            traffic_metrics::LANE_PROBER,
                            "missing",
                        );
                        violations.push(ConsistencyViolation {
                            person_id,
                            key,
                            expected: serde_json::Value::String(marker),
                            actual: serde_json::Value::Null,
                        });
                    }
                    Err(e) => {
                        collector.reads.record_failure();
                        traffic_metrics::record_read_failed(
                            traffic_metrics::LANE_PROBER,
                            traffic_metrics::status_reason(&e),
                        );
                        tracing::warn!(person_id, error = %e, "probe read failed");
                    }
                }
            }
            for check in followed_checks {
                violations.extend(check.await.unwrap_or_default());
            }
            violations
        }));
    }

    let mut all_violations = Vec::new();
    for handle in handles {
        all_violations.extend(handle.await.context("prober task panicked")?);
    }
    Ok(all_violations)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_follower_must_show_a_write_only_when_it_was_confirmed_after_the_ack() {
        let acked_at = Instant::now();
        let asked_at = acked_at + Duration::from_secs(2);
        let ms = Duration::from_millis;
        let cases = [
            ("confirmed just before it answered", ms(100), true),
            ("confirmed after the ack", ms(1_998), true),
            (
                "confirmed within the age's resolution of the ack",
                ms(1_999),
                false,
            ),
            ("confirmed at the ack", ms(2_000), false),
            ("confirmed before the ack", ms(3_000), false),
        ];

        for (case, follower_age, must_show) in cases {
            assert_eq!(
                confirmed_since_ack(acked_at, asked_at, follower_age),
                must_show,
                "{case}"
            );
        }
    }
}
