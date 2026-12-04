//! Bounds each personhog call by the persons DB deadline, caps the calls in flight in a pod,
//! and retries a fast connection failure once.

use std::collections::HashMap;
use std::error::Error as _;
use std::future::Future;
use std::time::Duration;

use common_types::{PersonId, TeamId};
use metrics::histogram;
use personhog_common::client::{ChannelSettings, Keepalive, RouterClient};
use personhog_common::grpc::code_as_str;
use personhog_proto::personhog::types::v1::{
    GetFlagContextRequest, GetFlagContextResponse, GroupIdentifier, ResolvePersonIdsRequest,
};
use tokio::sync::Semaphore;
use tokio::time::Instant;
use tonic::codegen::http::uri::Authority;
use tonic::{Code, Status};

use crate::cohorts::cohort_models::CohortId;
use crate::flags::flag_group_type_mapping::GroupTypeIndex;
use crate::metrics::consts::FLAG_PERSONHOG_CALL_DURATION_MS;

/// A Service pins each connection to one router pod, so this many router pods share a pod's calls.
const CHANNELS: usize = 4;

/// Caps what one pod asks of a slow personhog, whose replicas shed load above a fixed concurrency.
const MAX_IN_FLIGHT: usize = 32;

const KEEPALIVE: Keepalive = Keepalive {
    interval: Duration::from_secs(10),
    timeout: Duration::from_secs(3),
};

const CLIENT_NAME: &str = "feature-flags";

/// Keeps only the status code, so personhog's error text cannot reach a response.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum PersonhogError {
    #[error("the persons DB deadline passed before personhog answered")]
    Deadline,
    #[error("all {MAX_IN_FLIGHT} personhog call permits are in use")]
    BulkheadFull,
    #[error("personhog did not answer within PERSONHOG_TIMEOUT_MS")]
    Timeout,
    #[error("the connection to personhog failed")]
    Connection,
    #[error("personhog answered with status {}", code_as_str(*.0))]
    Status(Code),
}

impl PersonhogError {
    fn as_str(self) -> &'static str {
        match self {
            Self::Deadline => "deadline",
            Self::BulkheadFull => "bulkhead_full",
            Self::Timeout => "timeout",
            Self::Connection => "connection",
            Self::Status(code) => code_as_str(code),
        }
    }
}

pub(crate) fn outcome_label<T>(result: &Result<T, PersonhogError>) -> &'static str {
    match result {
        Ok(_) => "ok",
        Err(error) => error.as_str(),
    }
}

impl From<&Status> for PersonhogError {
    fn from(failure: &Status) -> Self {
        if is_connection_failure(failure) {
            Self::Connection
        } else {
            Self::Status(failure.code())
        }
    }
}

#[derive(Debug, Clone, Copy)]
enum Method {
    ResolvePersonIds,
    GetFlagContext,
}

impl Method {
    const fn as_str(self) -> &'static str {
        match self {
            Self::ResolvePersonIds => "ResolvePersonIds",
            Self::GetFlagContext => "GetFlagContext",
        }
    }
}

/// Keeps personhog's wire types inside this module.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FlagContextQuery {
    pub team_id: TeamId,
    pub person_id: Option<PersonId>,
    pub static_cohort_ids: Vec<CohortId>,
    pub groups: HashMap<GroupTypeIndex, String>,
}

impl From<FlagContextQuery> for GetFlagContextRequest {
    fn from(query: FlagContextQuery) -> Self {
        Self {
            team_id: query.team_id.into(),
            person_id: query.person_id,
            static_cohort_ids: query
                .static_cohort_ids
                .into_iter()
                .map(Into::into)
                .collect(),
            group_identifiers: query
                .groups
                .into_iter()
                .map(|(group_type_index, group_key)| GroupIdentifier {
                    group_type_index,
                    group_key,
                })
                .collect(),
            override_distinct_ids: Vec::new(),
        }
    }
}

pub struct PersonhogClient {
    router: RouterClient,
    timeout: Duration,
    in_flight: Semaphore,
}

impl PersonhogClient {
    pub fn new(addr: &Authority, timeout: Duration) -> Result<Self, tonic::transport::Error> {
        let router = RouterClient::with_channel_settings(
            &format!("http://{addr}"),
            timeout,
            CHANNELS,
            ChannelSettings {
                keepalive: Some(KEEPALIVE),
                ..ChannelSettings::default()
            },
        )?
        .with_client_name(CLIENT_NAME);
        Ok(Self {
            router,
            timeout,
            in_flight: Semaphore::new(MAX_IN_FLIGHT),
        })
    }

    pub async fn resolve_person_id(
        &self,
        team_id: TeamId,
        distinct_id: &str,
        deadline: Option<Instant>,
    ) -> Result<Option<PersonId>, PersonhogError> {
        let request = ResolvePersonIdsRequest {
            team_id: team_id.into(),
            distinct_ids: vec![distinct_id.to_owned()],
            read_options: None,
        };
        let response = self
            .call(Method::ResolvePersonIds, deadline, |timeout| {
                self.router.resolve_person_ids(request.clone(), timeout)
            })
            .await?;
        Ok(response
            .results
            .into_iter()
            .find(|resolved| resolved.distinct_id == distinct_id)
            .map(|resolved| resolved.person_id))
    }

    pub async fn flag_context(
        &self,
        query: FlagContextQuery,
        deadline: Option<Instant>,
    ) -> Result<GetFlagContextResponse, PersonhogError> {
        let request = GetFlagContextRequest::from(query);
        self.call(Method::GetFlagContext, deadline, |timeout| {
            self.router.get_flag_context(request.clone(), timeout)
        })
        .await
    }

    /// `RouterClient` records each attempt, but not one that this call's timer drops.
    async fn call<T, Fut>(
        &self,
        method: Method,
        deadline: Option<Instant>,
        attempt: impl FnMut(Duration) -> Fut,
    ) -> Result<T, PersonhogError>
    where
        Fut: Future<Output = Result<T, Status>>,
    {
        let started = Instant::now();
        let result = self
            .attempt_within_budget(method, started, deadline, attempt)
            .await;
        histogram!(
            FLAG_PERSONHOG_CALL_DURATION_MS,
            "method" => method.as_str(),
            "outcome" => outcome_label(&result)
        )
        .record(started.elapsed().as_secs_f64() * 1000.0);
        result
    }

    async fn attempt_within_budget<T, Fut>(
        &self,
        method: Method,
        started: Instant,
        deadline: Option<Instant>,
        mut attempt: impl FnMut(Duration) -> Fut,
    ) -> Result<T, PersonhogError>
    where
        Fut: Future<Output = Result<T, Status>>,
    {
        let budget = CallBudget::new(started, self.timeout, deadline)?;
        let _permit = self
            .in_flight
            .try_acquire()
            .map_err(|_| PersonhogError::BulkheadFull)?;

        let failure = match budget.bound(attempt(budget.left())).await? {
            Ok(answer) => return Ok(answer),
            Err(failure) => failure,
        };
        log_failure(method, &failure);
        if !budget.retries(&failure, Instant::now()) {
            return Err(PersonhogError::from(&failure));
        }
        budget
            .bound(attempt(budget.left()))
            .await?
            .map_err(|failure| {
                log_failure(method, &failure);
                PersonhogError::from(&failure)
            })
    }
}

fn log_failure(method: Method, status: &Status) {
    tracing::debug!(
        method = method.as_str(),
        code = code_as_str(status.code()),
        detail = status.message(),
        "personhog call failed"
    );
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Limit {
    Timeout,
    PersonsDeadline,
}

/// tonic's `grpc-timeout` timer starts once a connection is ready, so it cannot bound a connect.
#[derive(Debug, Clone, Copy)]
struct CallBudget {
    started: Instant,
    ends: Instant,
    limit: Limit,
}

impl CallBudget {
    fn new(
        now: Instant,
        timeout: Duration,
        deadline: Option<Instant>,
    ) -> Result<Self, PersonhogError> {
        let timeout_ends = now + timeout;
        let (ends, limit) = match deadline {
            Some(deadline) if deadline <= now => return Err(PersonhogError::Deadline),
            Some(deadline) if deadline < timeout_ends => (deadline, Limit::PersonsDeadline),
            Some(_) | None => (timeout_ends, Limit::Timeout),
        };
        Ok(Self {
            started: now,
            ends,
            limit,
        })
    }

    fn left(&self) -> Duration {
        self.ends.saturating_duration_since(Instant::now())
    }

    /// tonic's and the router's timers start after this budget's, so their failure, mostly
    /// `Cancelled`, arrives once it has run out. In the same tick `timeout_at` polls the attempt
    /// first, so a failure past the end counts as the budget running out.
    async fn bound<T>(
        &self,
        attempt: impl Future<Output = Result<T, Status>>,
    ) -> Result<Result<T, Status>, PersonhogError> {
        match tokio::time::timeout_at(self.ends, attempt).await {
            Ok(Err(_)) if Instant::now() >= self.ends => Err(self.expired()),
            Ok(result) => Ok(result),
            Err(_elapsed) => Err(self.expired()),
        }
    }

    fn expired(&self) -> PersonhogError {
        match self.limit {
            Limit::Timeout => PersonhogError::Timeout,
            Limit::PersonsDeadline => PersonhogError::Deadline,
        }
    }

    /// A retry late in the budget has too little time left to get an answer.
    fn retries(&self, failure: &Status, now: Instant) -> bool {
        is_connection_failure(failure) && now < self.started + (self.ends - self.started) / 2
    }
}

/// tonic sets the transport error as the source of a status it saw on the connection. A status
/// the router answered with has none, and the router has already retried that failure.
fn is_connection_failure(failure: &Status) -> bool {
    failure.source().is_some()
        && matches!(
            failure.code(),
            Code::Unavailable | Code::Internal | Code::Unknown | Code::Cancelled
        )
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use metrics_util::debugging::{DebugValue, DebuggingRecorder};
    use rstest::rstest;

    use personhog_common::client::ROUTER_CLIENT_CALLS_TOTAL;

    use super::*;
    use crate::persons::personhog_test_support::{FakeRouter, Reply};
    use crate::utils::test_utils::counter_total;

    const TEAM_ID: TeamId = 7;
    const VISITOR: &str = "visitor";
    const PERSON_ID: PersonId = 42;

    async fn serve() -> FakeRouter {
        FakeRouter::serve(&[(VISITOR, PERSON_ID)]).await
    }

    fn client(router: &FakeRouter, timeout: Duration) -> PersonhogClient {
        PersonhogClient::new(&router.addr(), timeout).expect("a valid router address")
    }

    #[rstest]
    #[case::timeout_is_earlier(None, Duration::from_millis(1000))]
    #[case::persons_deadline_is_earlier(
        Some(Duration::from_millis(200)),
        Duration::from_millis(200)
    )]
    #[tokio::test]
    async fn a_call_tells_personhog_the_earlier_of_its_timeout_and_the_persons_deadline(
        #[case] deadline_after: Option<Duration>,
        #[case] limit: Duration,
    ) {
        let router = serve().await;
        let client = client(&router, Duration::from_millis(1000));

        let deadline = deadline_after.map(|after| Instant::now() + after);
        client
            .resolve_person_id(TEAM_ID, VISITOR, deadline)
            .await
            .unwrap();

        let sent = router.calls()[0].grpc_timeout();
        assert!(
            sent <= limit && sent > limit - Duration::from_millis(100),
            "sent {sent:?}, limit {limit:?}"
        );
    }

    #[rstest]
    #[case::shed_or_exhausted_pool(Code::Unavailable)]
    #[case::query_error(Code::Internal)]
    #[case::an_answer_about_the_request(Code::InvalidArgument)]
    #[tokio::test]
    async fn a_failure_the_router_answers_with_is_not_retried(#[case] code: Code) {
        let router = serve().await;
        router.script([Reply::Fail(code)]);
        let client = client(&router, Duration::from_secs(5));

        let result = client.resolve_person_id(TEAM_ID, VISITOR, None).await;

        assert_eq!(result, Err(PersonhogError::Status(code)));
        assert_eq!(router.calls().len(), 1);
    }

    #[tokio::test]
    async fn a_refused_connection_is_retried_once() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let closed_port = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        let addr = closed_port.to_string().parse().unwrap();
        let client =
            PersonhogClient::new(&addr, Duration::from_secs(5)).expect("a valid router address");

        let result = client.resolve_person_id(TEAM_ID, VISITOR, None).await;

        assert_eq!(result, Err(PersonhogError::Connection));
        assert_eq!(
            counter_total(&snapshotter, ROUTER_CLIENT_CALLS_TOTAL, &[]),
            2
        );
    }

    #[derive(Debug, Clone, Copy)]
    enum Origin {
        Connection,
        Router,
    }

    fn failure(code: Code, origin: Origin) -> Status {
        let mut status = Status::new(code, "failure");
        match origin {
            Origin::Connection => {
                status.set_source(Arc::new(std::io::Error::other("connection reset")));
            }
            Origin::Router => {}
        }
        status
    }

    #[rstest]
    #[case::unavailable(Code::Unavailable, Origin::Connection, 100, true)]
    #[case::internal(Code::Internal, Origin::Connection, 100, true)]
    #[case::unknown(Code::Unknown, Origin::Connection, 100, true)]
    #[case::cancelled(Code::Cancelled, Origin::Connection, 100, true)]
    #[case::just_before_half(Code::Unavailable, Origin::Connection, 499, true)]
    #[case::at_half(Code::Unavailable, Origin::Connection, 500, false)]
    #[case::late(Code::Cancelled, Origin::Connection, 900, false)]
    #[case::too_many_pings(Code::ResourceExhausted, Origin::Connection, 100, false)]
    #[case::router_shed(Code::Unavailable, Origin::Router, 100, false)]
    #[case::router_query_error(Code::Internal, Origin::Router, 100, false)]
    #[case::router_deadline_exceeded(Code::DeadlineExceeded, Origin::Router, 100, false)]
    fn only_a_connection_failure_in_the_first_half_of_the_budget_is_retried(
        #[case] code: Code,
        #[case] origin: Origin,
        #[case] failed_after_ms: u64,
        #[case] retried: bool,
    ) {
        let started = Instant::now();
        let budget = CallBudget::new(started, Duration::from_millis(1000), None).unwrap();

        let failed_at = started + Duration::from_millis(failed_after_ms);

        assert_eq!(budget.retries(&failure(code, origin), failed_at), retried);
    }

    #[rstest]
    #[case::timeout(
        Duration::from_millis(50),
        Duration::from_secs(5),
        PersonhogError::Timeout,
        1
    )]
    #[case::persons_deadline(
        Duration::from_secs(5),
        Duration::from_millis(50),
        PersonhogError::Deadline,
        1
    )]
    #[case::persons_deadline_already_passed(
        Duration::from_secs(5),
        Duration::ZERO,
        PersonhogError::Deadline,
        0
    )]
    #[tokio::test]
    async fn a_stalled_call_ends_at_its_earlier_limit_without_a_retry(
        #[case] timeout: Duration,
        #[case] deadline_after: Duration,
        #[case] expected: PersonhogError,
        #[case] at_most_calls: usize,
    ) {
        let router = serve().await;
        router.script([Reply::Stall, Reply::Stall]);
        let client = client(&router, timeout);

        let deadline = Instant::now() + deadline_after;
        let result = client
            .resolve_person_id(TEAM_ID, VISITOR, Some(deadline))
            .await;

        assert_eq!(result, Err(expected));
        assert!(router.calls().len() <= at_most_calls);
    }

    #[rstest]
    #[case::at_the_limit(Duration::ZERO, Err(PersonhogError::Timeout))]
    #[case::before_the_limit(Duration::from_millis(1), Ok(Err(Code::Cancelled)))]
    #[tokio::test(start_paused = true)]
    async fn a_failure_once_the_budget_runs_out_is_the_budget_running_out(
        #[case] before_the_limit: Duration,
        #[case] expected: Result<Result<(), Code>, PersonhogError>,
    ) {
        let budget = CallBudget::new(Instant::now(), Duration::from_millis(100), None).unwrap();
        let attempt = async {
            tokio::time::sleep_until(budget.ends - before_the_limit).await;
            Err::<(), _>(Status::cancelled("Timeout expired"))
        };

        let result = budget.bound(attempt).await;

        assert_eq!(
            result.map(|attempt| attempt.map_err(|status| status.code())),
            expected
        );
    }

    #[tokio::test]
    async fn a_call_over_the_in_flight_cap_fails_at_once_until_a_permit_returns() {
        let router = serve().await;
        router.script([Reply::Stall; MAX_IN_FLIGHT]);
        let client = Arc::new(client(&router, Duration::from_secs(30)));
        let mut stalled: Vec<_> = (0..MAX_IN_FLIGHT)
            .map(|_| {
                let client = Arc::clone(&client);
                tokio::spawn(async move { client.resolve_person_id(TEAM_ID, VISITOR, None).await })
            })
            .collect();
        router.wait_for_calls(MAX_IN_FLIGHT).await;

        let over_the_cap = client.resolve_person_id(TEAM_ID, VISITOR, None).await;

        assert_eq!(over_the_cap, Err(PersonhogError::BulkheadFull));
        assert_eq!(router.calls().len(), MAX_IN_FLIGHT);

        let returned = stalled.pop().unwrap();
        returned.abort();
        assert!(returned.await.unwrap_err().is_cancelled());

        let after_a_permit_returns = client.resolve_person_id(TEAM_ID, VISITOR, None).await;

        assert_eq!(after_a_permit_returns, Ok(Some(PERSON_ID)));
        stalled.iter().for_each(tokio::task::JoinHandle::abort);
    }

    #[tokio::test]
    async fn every_call_records_its_outcome_including_a_timed_out_one() {
        let recorder = DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);
        let router = serve().await;
        router.script([Reply::Stall]);
        let impatient = client(&router, Duration::from_millis(50));
        let patient = client(&router, Duration::from_secs(5));

        let timed_out = impatient.resolve_person_id(TEAM_ID, VISITOR, None).await;
        let answered = patient
            .flag_context(FlagContextQuery::default(), None)
            .await;

        assert_eq!(timed_out, Err(PersonhogError::Timeout));
        assert!(answered.is_ok());
        let mut samples: Vec<_> = snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .filter(|(key, ..)| key.key().name() == FLAG_PERSONHOG_CALL_DURATION_MS)
            .map(|(key, _, _, value)| {
                let labels: Vec<_> = key
                    .key()
                    .labels()
                    .map(|label| format!("{}={}", label.key(), label.value()))
                    .collect();
                let DebugValue::Histogram(durations) = value else {
                    panic!("{FLAG_PERSONHOG_CALL_DURATION_MS} must be a histogram, got {value:?}");
                };
                let durations: Vec<f64> = durations.into_iter().map(|d| d.into_inner()).collect();
                (labels, durations)
            })
            .collect();
        samples.sort_by(|a, b| a.0.cmp(&b.0));

        assert_eq!(samples.len(), 2);
        assert_eq!(samples[0].0, ["method=GetFlagContext", "outcome=ok"]);
        assert_eq!(samples[1].0, ["method=ResolvePersonIds", "outcome=timeout"]);
        assert_eq!(samples[1].1.len(), 1);
        assert!(samples[1].1[0] >= 50.0, "{:?}", samples[1].1);
    }
}
