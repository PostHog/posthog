//! A throwaway latency probe. For a sampled share of Postgres property fetches, a detached task
//! makes the two personhog calls of the person read and drops the answers.

use std::collections::HashMap;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

use common_types::TeamId;
use metrics::histogram;
use personhog_proto::personhog::types::v1::{GetFlagContextRequest, GroupIdentifier};
use rand::Rng;
use tokio::time::Instant;
use tonic::codegen::http::uri::Authority;

use crate::cohorts::cohort_models::CohortId;
use crate::flags::flag_group_type_mapping::GroupTypeIndex;
use crate::metrics::consts::FLAG_PERSONHOG_READ_DURATION_MS;
use crate::persons::personhog::PersonhogClient;

/// `Rng::gen_bool` panics on a share outside 0 to 1, so parsing refuses one at startup.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SampleRate(f64);

impl SampleRate {
    pub const NEVER: Self = Self(0.0);

    fn sampled(self) -> bool {
        rand::thread_rng().gen_bool(self.0)
    }
}

impl FromStr for SampleRate {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        let invalid = || format!("expected a percentage from 0 to 100, got {s:?}");
        let percentage: f64 = s.trim().parse().map_err(|_| invalid())?;
        if !(0.0..=100.0).contains(&percentage) {
            return Err(invalid());
        }
        Ok(Self(percentage / 100.0))
    }
}

#[derive(Clone)]
pub struct PersonhogProbe {
    client: Arc<PersonhogClient>,
    rate: SampleRate,
}

impl PersonhogProbe {
    pub fn from_config(
        addr: &str,
        timeout: Duration,
        rate: SampleRate,
    ) -> Result<Option<Self>, String> {
        if rate == SampleRate::NEVER {
            return Ok(None);
        }
        // Without a valid port the client dials port 80, so every call would fail.
        if !addr
            .parse::<Authority>()
            .is_ok_and(|authority| authority.port_u16().is_some())
        {
            return Err(format!("PERSONHOG_ADDR must be host:port, got {addr:?}"));
        }
        if timeout.is_zero() {
            return Err("PERSONHOG_TIMEOUT_MS is 0, so every personhog call would time out".into());
        }
        let client = PersonhogClient::new(addr, timeout)
            .map_err(|e| format!("invalid PERSONHOG_ADDR: {e}"))?;
        Ok(Some(Self {
            client: Arc::new(client),
            rate,
        }))
    }

    pub fn sample(
        &self,
        team_id: TeamId,
        distinct_id: &str,
        static_cohort_ids: &[CohortId],
        groups: &HashMap<GroupTypeIndex, String>,
        deadline: Option<Instant>,
    ) {
        if !self.rate.sampled() {
            return;
        }
        let context = GetFlagContextRequest {
            team_id: i64::from(team_id),
            person_id: None,
            static_cohort_ids: static_cohort_ids.iter().map(|&id| i64::from(id)).collect(),
            group_identifiers: groups
                .iter()
                .map(|(&group_type_index, group_key)| GroupIdentifier {
                    group_type_index,
                    group_key: group_key.clone(),
                })
                .collect(),
            override_distinct_ids: Vec::new(),
        };
        // Detached, so the request never waits. The task cannot reach the request's canonical log.
        tokio::spawn(read_person(
            Arc::clone(&self.client),
            team_id,
            distinct_id.to_owned(),
            context,
            deadline,
        ));
    }
}

async fn read_person(
    client: Arc<PersonhogClient>,
    team_id: TeamId,
    distinct_id: String,
    mut context: GetFlagContextRequest,
    deadline: Option<Instant>,
) {
    let started = Instant::now();
    let read = async {
        let person_id = client
            .resolve_person_id(team_id, &distinct_id, deadline)
            .await?;
        if person_id.is_none() && context.group_identifiers.is_empty() {
            return Ok(());
        }
        context.person_id = person_id;
        // Dropped, because the probe measures the call and serves nothing.
        client.flag_context(context, deadline).await.map(drop)
    };
    let outcome = match read.await {
        Ok(()) => "ok",
        Err(error) => error.as_str(),
    };
    histogram!(FLAG_PERSONHOG_READ_DURATION_MS, "outcome" => outcome)
        .record(started.elapsed().as_secs_f64() * 1000.0);
}

#[cfg(test)]
mod tests {
    use common_types::PersonId;
    use metrics_util::debugging::{DebugValue, DebuggingRecorder};
    use personhog_proto::personhog::types::v1::ResolvePersonIdsRequest;
    use rstest::rstest;

    use super::*;
    use crate::persons::personhog_test_support::{FakeRouter, Message};

    const TEAM_ID: TeamId = 7;
    const VISITOR: &str = "visitor";

    #[rstest]
    #[case::off("0", 0.0)]
    #[case::fraction("0.5", 0.005)]
    #[case::padded(" 4 ", 0.04)]
    #[case::every_request("100", 1.0)]
    fn a_percentage_parses_to_a_share_of_requests(#[case] raw: &str, #[case] share: f64) {
        assert_eq!(raw.parse::<SampleRate>(), Ok(SampleRate(share)));
    }

    #[rstest]
    #[case::above_every_request("100.5")]
    #[case::negative("-1")]
    #[case::not_a_number("NaN")]
    #[case::infinite("inf")]
    #[case::with_a_unit("4%")]
    fn a_share_outside_every_request_is_refused(#[case] raw: &str) {
        assert_eq!(
            raw.parse::<SampleRate>(),
            Err(format!("expected a percentage from 0 to 100, got {raw:?}"))
        );
    }

    #[rstest]
    #[case::no_address(
        "",
        Duration::from_secs(1),
        r#"PERSONHOG_ADDR must be host:port, got """#
    )]
    #[case::port_not_a_number(
        "router:port",
        Duration::from_secs(1),
        r#"PERSONHOG_ADDR must be host:port, got "router:port""#
    )]
    #[case::with_a_scheme(
        "http://router:50051",
        Duration::from_secs(1),
        r#"PERSONHOG_ADDR must be host:port, got "http://router:50051""#
    )]
    #[case::zero_timeout(
        "127.0.0.1:1",
        Duration::ZERO,
        "PERSONHOG_TIMEOUT_MS is 0, so every personhog call would time out"
    )]
    #[tokio::test]
    async fn a_probe_that_cannot_measure_is_refused_at_startup(
        #[case] addr: &str,
        #[case] timeout: Duration,
        #[case] refusal: &str,
    ) {
        let every_request = "100".parse().unwrap();

        let probe = PersonhogProbe::from_config(addr, timeout, every_request);

        assert_eq!(probe.err().as_deref(), Some(refusal));
    }

    #[rstest]
    #[case::known_person(&[(VISITOR, 42)], None, Some(Some(42)))]
    #[case::no_person_with_a_group(
        &[],
        Some(GroupIdentifier { group_type_index: 1, group_key: "acme".into() }),
        Some(None)
    )]
    #[case::no_person_and_no_group(&[], None, None)]
    #[tokio::test]
    async fn a_probe_resolves_the_visitor_then_reads_only_a_context_it_needs(
        #[case] persons: &[(&str, PersonId)],
        #[case] group: Option<GroupIdentifier>,
        #[case] context_person: Option<Option<PersonId>>,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let router = FakeRouter::serve(persons).await;
        let client = PersonhogClient::new(&router.addr(), Duration::from_secs(5)).unwrap();
        let context = GetFlagContextRequest {
            team_id: i64::from(TEAM_ID),
            static_cohort_ids: vec![3],
            group_identifiers: group.into_iter().collect(),
            ..GetFlagContextRequest::default()
        };

        read_person(
            Arc::new(client),
            TEAM_ID,
            VISITOR.to_string(),
            context.clone(),
            None,
        )
        .await;

        let expected_context = context_person.map(|person_id| {
            Message::GetFlagContext(GetFlagContextRequest {
                person_id,
                ..context
            })
        });
        let messages: Vec<_> = router
            .calls()
            .into_iter()
            .map(|call| call.message)
            .collect();
        assert_eq!(
            messages,
            std::iter::once(Message::ResolvePersonIds(ResolvePersonIdsRequest {
                team_id: i64::from(TEAM_ID),
                distinct_ids: vec![VISITOR.to_string()],
                read_options: None,
            }))
            .chain(expected_context)
            .collect::<Vec<_>>()
        );
        let reads: Vec<_> = snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .filter(|(key, ..)| key.key().name() == FLAG_PERSONHOG_READ_DURATION_MS)
            .map(|(key, _, _, value)| {
                let DebugValue::Histogram(durations) = value else {
                    panic!("{FLAG_PERSONHOG_READ_DURATION_MS} must be a histogram, got {value:?}");
                };
                let labels: Vec<_> = key.key().labels().map(|label| label.value()).collect();
                (labels.join(","), durations.len())
            })
            .collect();
        assert_eq!(reads, [("ok".to_string(), 1)], "one sample per read");
    }
}
