//! A throwaway latency probe. For a sampled share of Postgres property fetches, a detached task
//! makes the two personhog calls of the person read and drops the answers.

use std::collections::HashMap;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

use common_types::TeamId;
use metrics::histogram;
use rand::Rng;
use tokio::time::Instant;
use tonic::codegen::http::uri::Authority;

use crate::cohorts::cohort_models::CohortId;
use crate::flags::flag_group_type_mapping::GroupTypeIndex;
use crate::metrics::consts::FLAG_PERSONHOG_READ_DURATION_MS;
use crate::persons::personhog::{outcome_label, FlagContextQuery, PersonhogClient};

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

#[derive(Debug, thiserror::Error)]
pub enum ProbeConfigError {
    #[error("PERSONHOG_ADDR must be host:port, got {0:?}")]
    Addr(String),
    #[error("PERSONHOG_TIMEOUT_MS is 0, so every personhog call would time out")]
    ZeroTimeout,
    #[error("invalid PERSONHOG_ADDR: {0}")]
    Endpoint(tonic::transport::Error),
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
    ) -> Result<Option<Self>, ProbeConfigError> {
        if rate == SampleRate::NEVER {
            return Ok(None);
        }
        // Without a valid port the client dials port 80, so every call would fail.
        let authority = addr
            .parse::<Authority>()
            .ok()
            .filter(|authority| authority.port_u16().is_some())
            .ok_or_else(|| ProbeConfigError::Addr(addr.to_owned()))?;
        if timeout.is_zero() {
            return Err(ProbeConfigError::ZeroTimeout);
        }
        let client =
            PersonhogClient::new(&authority, timeout).map_err(ProbeConfigError::Endpoint)?;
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
        let query = FlagContextQuery {
            team_id,
            person_id: None,
            static_cohort_ids: static_cohort_ids.to_vec(),
            groups: groups.clone(),
        };
        // Detached, so the request never waits. The task cannot reach the request's canonical log.
        tokio::spawn(read_person(
            Arc::clone(&self.client),
            distinct_id.to_owned(),
            query,
            deadline,
        ));
    }
}

async fn read_person(
    client: Arc<PersonhogClient>,
    distinct_id: String,
    mut query: FlagContextQuery,
    deadline: Option<Instant>,
) {
    let started = Instant::now();
    let read = async {
        let person_id = client
            .resolve_person_id(query.team_id, &distinct_id, deadline)
            .await?;
        if person_id.is_none() && query.groups.is_empty() {
            return Ok(());
        }
        query.person_id = person_id;
        // Dropped, because the probe measures the call and serves nothing.
        client.flag_context(query, deadline).await.map(drop)
    };
    let result = read.await;
    histogram!(FLAG_PERSONHOG_READ_DURATION_MS, "outcome" => outcome_label(&result))
        .record(started.elapsed().as_secs_f64() * 1000.0);
}

#[cfg(test)]
mod tests {
    use common_types::PersonId;
    use metrics_util::debugging::DebuggingRecorder;
    use personhog_proto::personhog::types::v1::{
        GetFlagContextRequest, GroupIdentifier, ResolvePersonIdsRequest,
    };
    use rstest::rstest;
    use tonic::Code;

    use super::*;
    use crate::persons::personhog_test_support::{FakeRouter, Message, Reply};
    use crate::utils::test_utils::histogram_samples;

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

        assert_eq!(probe.err().map(|e| e.to_string()).as_deref(), Some(refusal));
    }

    #[rstest]
    #[case::known_person(&[(VISITOR, 42)], None, Some(Some(42)), None, "ok")]
    #[case::no_person_with_a_group(
        &[],
        Some(GroupIdentifier { group_type_index: 1, group_key: "acme".into() }),
        Some(None),
        None,
        "ok"
    )]
    #[case::no_person_and_no_group(&[], None, None, None, "ok")]
    #[case::resolve_fails(
        &[(VISITOR, 42)],
        Some(GroupIdentifier { group_type_index: 1, group_key: "acme".into() }),
        None,
        Some(Reply::Fail(Code::Unavailable)),
        "unavailable"
    )]
    #[tokio::test]
    async fn a_probe_resolves_the_visitor_then_reads_only_a_context_it_needs(
        #[case] persons: &[(&str, PersonId)],
        #[case] group: Option<GroupIdentifier>,
        #[case] context_person: Option<Option<PersonId>>,
        #[case] resolve_reply: Option<Reply>,
        #[case] outcome: &str,
    ) {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let router = FakeRouter::serve(persons).await;
        router.script(resolve_reply);
        let client = PersonhogClient::new(&router.addr(), Duration::from_secs(5)).unwrap();
        let query = FlagContextQuery {
            team_id: TEAM_ID,
            static_cohort_ids: vec![3],
            groups: group
                .iter()
                .map(|group| (group.group_type_index, group.group_key.clone()))
                .collect(),
            ..FlagContextQuery::default()
        };

        read_person(Arc::new(client), VISITOR.to_string(), query, None).await;

        let expected_context = context_person.map(|person_id| {
            Message::GetFlagContext(GetFlagContextRequest {
                team_id: TEAM_ID.into(),
                person_id,
                static_cohort_ids: vec![3],
                group_identifiers: group.into_iter().collect(),
                override_distinct_ids: vec![],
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
                team_id: TEAM_ID.into(),
                distinct_ids: vec![VISITOR.to_string()],
                read_options: None,
            }))
            .chain(expected_context)
            .collect::<Vec<_>>()
        );
        let reads: Vec<_> =
            histogram_samples(&snapshotter, FLAG_PERSONHOG_READ_DURATION_MS, ["outcome"])
                .into_iter()
                .map(|(labels, _)| labels)
                .collect();
        assert_eq!(reads, [[outcome]], "one sample per read");
    }
}
