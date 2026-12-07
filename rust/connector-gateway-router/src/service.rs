//! The Flight service: `DoAction` and `ListActions` pass through to a worker,
//! every other method answers `UNIMPLEMENTED`.
//!
//! Per call: size check, [`CallGate`], deadline, up to [`MAX_ATTEMPTS`]
//! [`attempt`]s, then the worker's stream is relayed with the deadline and the
//! response size limit applied to each item.

use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use common_worker_routing::{WorkerId, WorkerRegistry};
use futures::Stream;
use metrics::{counter, histogram};
use prost::Message;
use tokio::sync::mpsc;
use tokio::time::{timeout_at, Instant};
use tonic::codec::Streaming;
use tonic::metadata::{KeyAndValueRef, MetadataMap, MetadataValue};
use tonic::transport::Channel;
use tonic::{Code, Request, Response, Status};

use crate::attempt::{attempt, classify_stream_error, AttemptOutcome, BounceReason, Upstream};
use crate::deadline::DeadlinePolicy;
use crate::gate::{Admission, CallContext, CallGate, FlightMethod, OpenGate};
use crate::headers::{outgoing_metadata, ACTION, IDEMPOTENT};
use crate::metrics::{
    action_label, REQUESTS_TOTAL, REQUEST_DURATION_SECONDS, RESPONSE_BYTES, RETRIES_TOTAL,
};
use crate::pool::{Lease, WorkerPool};
use crate::proto::flight_service_client::FlightServiceClient;
use crate::proto::flight_service_server::{FlightService, FlightServiceServer};
use crate::proto::{
    Action, ActionType, Criteria, Empty, FlightData, FlightDescriptor, FlightInfo,
    HandshakeRequest, HandshakeResponse, PollInfo, PutResult, SchemaResult, Ticket,
};

/// Set on every error the router returns for a call that was not answered by
/// a worker: `bounced` (no worker started it) or `possibly_applied` (it was
/// sent, and a worker may have run it).
pub const ATTEMPT_HEADER: &str = "x-connector-attempt";

/// Attempts per call, the first one included.
pub const MAX_ATTEMPTS: usize = 3;

/// The actions that the contract marks as not idempotent
/// (`ACTIONS` in
/// `products/warehouse_sources/backend/connector_gateway/contract.py`).
/// Keep this list the same as the contract.
pub const NON_IDEMPOTENT_ACTIONS: [&str; 8] = [
    "webhook.create",
    "webhook.sync_events",
    "webhook.delete",
    "webhook.inputs_updated",
    "cdc.setup_resources",
    "cdc.cleanup_resources",
    "cdc.recreate_stream",
    "cdc.alter_tables",
];

/// Whether the call is safe to run twice: the caller sent
/// `x-connector-idempotent: true`, and the contract does not mark the action
/// as not idempotent. The token gate verifies that `action_type` is the
/// action of the token, so a caller cannot make a non-idempotent action
/// retryable with the header.
pub fn is_idempotent(metadata: &MetadataMap, action_type: &str) -> bool {
    let header_says_true = metadata
        .get(IDEMPOTENT)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.trim().eq_ignore_ascii_case("true"));
    header_says_true && !NON_IDEMPOTENT_ACTIONS.contains(&action_type)
}

/// Limits the router applies to every call.
#[derive(Clone, Copy, Debug)]
pub struct RouterSettings {
    pub deadline: DeadlinePolicy,
    pub max_request_bytes: usize,
    pub max_response_bytes: usize,
}

impl Default for RouterSettings {
    fn default() -> Self {
        Self {
            deadline: DeadlinePolicy {
                default: Duration::from_secs(30),
                max: Duration::from_secs(60),
                margin: Duration::from_millis(50),
            },
            max_request_bytes: 1024 * 1024,
            max_response_bytes: 16 * 1024 * 1024,
        }
    }
}

type ResponseStream<T> = Pin<Box<dyn Stream<Item = Result<T, Status>> + Send + 'static>>;

#[derive(Clone)]
pub struct ConnectorRouter {
    pool: Arc<WorkerPool>,
    gate: Arc<dyn CallGate>,
    settings: RouterSettings,
}

impl ConnectorRouter {
    pub fn new(pool: Arc<WorkerPool>, settings: RouterSettings) -> Self {
        Self {
            pool,
            gate: Arc::new(OpenGate),
            settings,
        }
    }

    /// Replace the gate that admits each call.
    pub fn with_gate(mut self, gate: Arc<dyn CallGate>) -> Self {
        self.gate = gate;
        self
    }

    pub fn into_server(self) -> FlightServiceServer<Self> {
        let s = self.settings;
        // Framing and the action type on top of the body limit; the handler
        // checks the body itself and gives the clearer error.
        FlightServiceServer::new(self)
            .max_decoding_message_size(s.max_request_bytes + 64 * 1024)
            .max_encoding_message_size(s.max_response_bytes + 64 * 1024)
    }

    /// The forward of one call, with its retries. This is the only place that
    /// may send a call twice.
    ///
    /// - `Delivered` and `Refused` end the call: the worker answered, and an
    ///   application error is never sent again.
    /// - `Bounced` goes to another worker: no worker started the call.
    /// - `PossiblyApplied` goes to another worker only when `idempotent`.
    ///
    /// Every attempt goes to a worker not tried before, with the time left
    /// before `deadline`, and at most [`MAX_ATTEMPTS`] are made. When no other
    /// worker is left, the caller gets the last worker's outcome.
    async fn forward<T, F, Fut>(
        &self,
        deadline: Instant,
        idempotent: bool,
        send: F,
    ) -> AttemptOutcome<T>
    where
        F: Fn(FlightServiceClient<Channel>, Duration) -> Fut,
        Fut: std::future::Future<Output = Result<Response<Streaming<T>>, Status>>,
    {
        let mut tried: Vec<WorkerId> = Vec::with_capacity(MAX_ATTEMPTS);
        let mut outcome = attempt(&self.pool, deadline, &mut tried, &send).await;
        while tried.len() < MAX_ATTEMPTS && may_retry(&outcome, idempotent) {
            if Instant::now() >= deadline {
                break;
            }
            let next = attempt(&self.pool, deadline, &mut tried, &send).await;
            if matches!(
                next,
                AttemptOutcome::Bounced {
                    reason: BounceReason::NoWorker,
                    ..
                }
            ) {
                break;
            }
            counter!(RETRIES_TOTAL, "reason" => outcome.label()).increment(1);
            outcome = next;
        }
        outcome
    }

    /// Turn the outcome of the forward into the caller's response.
    #[allow(clippy::result_large_err)] // tonic's handler signature returns `Status`.
    fn respond<T>(
        &self,
        outcome: AttemptOutcome<T>,
        call: CallRecord,
        admission: Admission,
        deadline: Instant,
    ) -> Result<Response<ResponseStream<T>>, Status>
    where
        T: Message + Send + 'static,
    {
        let label = outcome.label();
        match outcome {
            AttemptOutcome::Delivered(upstream) => {
                let relay = Relay {
                    upstream: Some(*upstream),
                    registry: Arc::clone(self.pool.registry()),
                    call,
                    _admission: admission,
                    deadline,
                    max_bytes: self.settings.max_response_bytes,
                    bytes: 0,
                };
                Ok(Response::new(relay.spawn()))
            }
            AttemptOutcome::Refused { status, .. } => {
                call.finish(label);
                Err(worker_status(&status))
            }
            AttemptOutcome::Bounced { reason, .. } => {
                call.finish(label);
                Err(bounced_status(reason))
            }
            AttemptOutcome::PossiblyApplied { status, .. } => {
                call.finish(label);
                let mut out = if status.code() == Code::DeadlineExceeded {
                    Status::deadline_exceeded("the worker did not answer before the deadline")
                } else {
                    Status::unavailable("the connection to the connector worker failed")
                };
                out.metadata_mut().insert(
                    ATTEMPT_HEADER,
                    MetadataValue::from_static("possibly_applied"),
                );
                Err(out)
            }
        }
    }
}

/// Whether the call may go to another worker after `outcome`.
fn may_retry<T>(outcome: &AttemptOutcome<T>, idempotent: bool) -> bool {
    match outcome {
        AttemptOutcome::Delivered(_) | AttemptOutcome::Refused { .. } => false,
        // With no routable worker there is nothing else to try.
        AttemptOutcome::Bounced { reason, .. } => {
            reason.retryable() && *reason != BounceReason::NoWorker
        }
        // A timed-out attempt has used up the deadline.
        AttemptOutcome::PossiblyApplied { status, .. } => {
            idempotent && status.code() != Code::DeadlineExceeded
        }
    }
}

/// Trailer prefix of the Arrow error details a pyarrow worker sends, such as
/// `x-arrow-status` and the `extra_info` of a `FlightError`.
const ARROW_TRAILER_PREFIX: &str = "x-arrow-";

/// An error status the worker sent, as the caller gets it: the code, message
/// and details, and only the Arrow trailers of its metadata.
fn worker_status(status: &Status) -> Status {
    let mut metadata = MetadataMap::new();
    for entry in status.metadata().iter() {
        match entry {
            KeyAndValueRef::Ascii(key, value) if key.as_str().starts_with(ARROW_TRAILER_PREFIX) => {
                metadata.append(key.clone(), value.clone());
            }
            KeyAndValueRef::Binary(key, value)
                if key.as_str().starts_with(ARROW_TRAILER_PREFIX) =>
            {
                metadata.append_bin(key.clone(), value.clone());
            }
            _ => {}
        }
    }
    Status::with_details_and_metadata(
        status.code(),
        status.message(),
        status.details().to_vec().into(),
        metadata,
    )
}

fn bounced_status(reason: BounceReason) -> Status {
    let mut status = match reason {
        BounceReason::NoWorker => Status::unavailable("no connector worker is available"),
        BounceReason::ConnectFailed | BounceReason::StreamRefused => {
            Status::unavailable("could not connect to a connector worker")
        }
        BounceReason::WorkerBusy => Status::resource_exhausted("the connector worker is busy"),
        BounceReason::WorkerUnavailable => {
            Status::unavailable("the connector worker is busy or draining")
        }
        BounceReason::DeadlineExhausted => {
            Status::deadline_exceeded("deadline passed before the call was sent")
        }
    };
    status
        .metadata_mut()
        .insert(ATTEMPT_HEADER, MetadataValue::from_static("bounced"));
    status
}

/// Counts one call when it ends. A call dropped before it ends counts as
/// `cancelled`.
struct CallRecord {
    method: FlightMethod,
    action: Arc<str>,
    start: Instant,
    done: bool,
}

impl CallRecord {
    fn new(method: FlightMethod, action: Arc<str>, start: Instant) -> Self {
        Self {
            method,
            action,
            start,
            done: false,
        }
    }

    fn finish(mut self, outcome: &'static str) {
        self.record(outcome);
    }

    fn record(&mut self, outcome: &'static str) {
        if self.done {
            return;
        }
        self.done = true;
        let method = self.method.as_str();
        counter!(REQUESTS_TOTAL, "method" => method, "action" => self.action.clone(), "outcome" => outcome)
            .increment(1);
        histogram!(REQUEST_DURATION_SECONDS, "method" => method, "action" => self.action.clone(), "outcome" => outcome)
            .record(self.start.elapsed().as_secs_f64());
    }
}

impl Drop for CallRecord {
    fn drop(&mut self) {
        self.record("cancelled");
    }
}

/// Items the relay may buffer ahead of a caller that reads slowly.
const RELAY_BUFFER: usize = 4;

/// Relays a worker's stream to the caller. Runs in its own task, so the
/// deadline still ends the call, and frees the worker, when the caller stops
/// reading.
struct Relay<T> {
    /// `None` once the relay has ended, which also releases the worker.
    upstream: Option<Upstream<T>>,
    registry: Arc<WorkerRegistry>,
    call: CallRecord,
    _admission: Admission,
    deadline: Instant,
    max_bytes: usize,
    bytes: usize,
}

impl<T> Relay<T>
where
    T: Message + Send + 'static,
{
    fn spawn(self) -> ResponseStream<T> {
        let (tx, rx) = mpsc::channel(RELAY_BUFFER);
        // The error that ends the stream when the caller's buffer was full.
        let last: Arc<Mutex<Option<Status>>> = Arc::default();
        tokio::spawn(self.run(tx, Arc::clone(&last)));
        Box::pin(futures::stream::unfold(
            (rx, last),
            |(mut rx, last)| async move {
                match rx.recv().await {
                    Some(item) => Some((item, (rx, last))),
                    None => {
                        let status = last.lock().unwrap_or_else(|p| p.into_inner()).take()?;
                        Some((Err(status), (rx, last)))
                    }
                }
            },
        ))
    }

    async fn run(mut self, tx: mpsc::Sender<Result<T, Status>>, last: Arc<Mutex<Option<Status>>>) {
        loop {
            let next = tokio::select! {
                next = self.next_item() => next,
                () = tx.closed() => {
                    self.end("cancelled", false);
                    return;
                }
            };
            let Some(item) = next else {
                return;
            };
            let is_last = item.is_err();
            match timeout_at(self.deadline, tx.send(item)).await {
                Ok(Ok(())) if is_last => return,
                Ok(Ok(())) => {}
                Ok(Err(_)) => {
                    self.end("cancelled", false);
                    return;
                }
                Err(_) => {
                    self.end("deadline_exceeded", false);
                    *last.lock().unwrap_or_else(|p| p.into_inner()) =
                        Some(Status::deadline_exceeded(
                            "the caller did not read the response before the deadline",
                        ));
                    return;
                }
            }
        }
    }

    async fn next_item(&mut self) -> Option<Result<T, Status>> {
        let upstream = self.upstream.as_mut()?;
        let next = if let Some(first) = upstream.first.take() {
            Ok(Some(first))
        } else if let Some(rest) = upstream.rest.as_mut() {
            match timeout_at(self.deadline, rest.message()).await {
                Ok(next) => next,
                Err(_) => {
                    self.end("deadline_exceeded", false);
                    return Some(Err(Status::deadline_exceeded(
                        "the worker did not finish before the deadline",
                    )));
                }
            }
        } else {
            Ok(None)
        };

        match next {
            Ok(Some(item)) => {
                self.bytes += item.encoded_len();
                if self.bytes > self.max_bytes {
                    self.end("response_too_large", false);
                    return Some(Err(Status::resource_exhausted(format!(
                        "the response is above the {} byte limit",
                        self.max_bytes
                    ))));
                }
                Some(Ok(item))
            }
            Ok(None) => {
                self.end("ok", false);
                None
            }
            Err(status) => {
                let (outcome, worker_error) = classify_stream_error(&status);
                self.end(outcome, worker_error);
                Some(Err(if outcome == "deadline_exceeded" {
                    Status::deadline_exceeded("the worker did not finish before the deadline")
                } else if outcome == "possibly_applied" {
                    let mut out =
                        Status::unavailable("the connection to the connector worker failed");
                    out.metadata_mut().insert(
                        ATTEMPT_HEADER,
                        MetadataValue::from_static("possibly_applied"),
                    );
                    out
                } else {
                    worker_status(&status)
                }))
            }
        }
    }

    /// End the relay: report to the registry, count the call, and release
    /// the worker.
    fn end(&mut self, outcome: &'static str, worker_error: bool) {
        if let Some(upstream) = self.upstream.take() {
            let lease: &Lease = &upstream.lease;
            self.registry.record_outcome(lease.worker(), worker_error);
        }
        histogram!(RESPONSE_BYTES, "method" => self.call.method.as_str()).record(self.bytes as f64);
        self.call.record(outcome);
    }
}

#[allow(clippy::result_large_err)] // tonic's handler signature returns `Status`.
fn unimplemented<T>(method: &str) -> Result<T, Status> {
    Err(Status::unimplemented(format!(
        "the connector router does not serve {method}"
    )))
}

#[tonic::async_trait]
impl FlightService for ConnectorRouter {
    type HandshakeStream = ResponseStream<HandshakeResponse>;
    type ListFlightsStream = ResponseStream<FlightInfo>;
    type DoGetStream = ResponseStream<FlightData>;
    type DoPutStream = ResponseStream<PutResult>;
    type DoExchangeStream = ResponseStream<FlightData>;
    type DoActionStream = ResponseStream<crate::proto::Result>;
    type ListActionsStream = ResponseStream<ActionType>;

    async fn do_action(
        &self,
        request: Request<Action>,
    ) -> Result<Response<Self::DoActionStream>, Status> {
        let start = Instant::now();
        let (metadata, _, action) = request.into_parts();
        let header_action = metadata.get(ACTION).and_then(|v| v.to_str().ok());
        let label = action_label(header_action.or(Some(action.r#type.as_str())));
        let call = CallRecord::new(FlightMethod::DoAction, label, start);

        if action.body.len() > self.settings.max_request_bytes {
            call.finish("request_too_large");
            return Err(Status::invalid_argument(format!(
                "the request body is {} bytes, above the {} byte limit",
                action.body.len(),
                self.settings.max_request_bytes
            )));
        }

        let context = CallContext {
            method: FlightMethod::DoAction,
            metadata: &metadata,
            action_type: Some(&action.r#type),
            body: Some(&action.body),
        };
        let admission = match self.gate.admit(&context).await {
            Ok(admission) => admission,
            Err(status) => {
                call.finish("rejected");
                return Err(status);
            }
        };

        let deadline = self.settings.deadline.deadline(start, &metadata);
        let idempotent = is_idempotent(&metadata, &action.r#type);
        let outcome = self
            .forward(deadline, idempotent, |mut client, remaining| {
                let mut request = Request::new(action.clone());
                *request.metadata_mut() = outgoing_metadata(&metadata, remaining);
                request.set_timeout(remaining);
                async move { client.do_action(request).await }
            })
            .await;
        self.respond(outcome, call, admission, deadline)
    }

    async fn list_actions(
        &self,
        request: Request<Empty>,
    ) -> Result<Response<Self::ListActionsStream>, Status> {
        let start = Instant::now();
        let metadata = request.into_parts().0;
        let call = CallRecord::new(FlightMethod::ListActions, action_label(None), start);

        let context = CallContext {
            method: FlightMethod::ListActions,
            metadata: &metadata,
            action_type: None,
            body: None,
        };
        let admission = match self.gate.admit(&context).await {
            Ok(admission) => admission,
            Err(status) => {
                call.finish("rejected");
                return Err(status);
            }
        };

        let deadline = self.settings.deadline.deadline(start, &metadata);
        // Listing the actions changes nothing on the worker.
        let outcome = self
            .forward(deadline, true, |mut client, remaining| {
                let mut request = Request::new(Empty {});
                *request.metadata_mut() = outgoing_metadata(&metadata, remaining);
                request.set_timeout(remaining);
                async move { client.list_actions(request).await }
            })
            .await;
        self.respond(outcome, call, admission, deadline)
    }

    async fn handshake(
        &self,
        _request: Request<Streaming<HandshakeRequest>>,
    ) -> Result<Response<Self::HandshakeStream>, Status> {
        unimplemented("Handshake")
    }

    async fn list_flights(
        &self,
        _request: Request<Criteria>,
    ) -> Result<Response<Self::ListFlightsStream>, Status> {
        unimplemented("ListFlights")
    }

    async fn get_flight_info(
        &self,
        _request: Request<FlightDescriptor>,
    ) -> Result<Response<FlightInfo>, Status> {
        unimplemented("GetFlightInfo")
    }

    async fn poll_flight_info(
        &self,
        _request: Request<FlightDescriptor>,
    ) -> Result<Response<PollInfo>, Status> {
        unimplemented("PollFlightInfo")
    }

    async fn get_schema(
        &self,
        _request: Request<FlightDescriptor>,
    ) -> Result<Response<SchemaResult>, Status> {
        unimplemented("GetSchema")
    }

    async fn do_get(
        &self,
        _request: Request<Ticket>,
    ) -> Result<Response<Self::DoGetStream>, Status> {
        unimplemented("DoGet")
    }

    async fn do_put(
        &self,
        _request: Request<Streaming<FlightData>>,
    ) -> Result<Response<Self::DoPutStream>, Status> {
        unimplemented("DoPut")
    }

    async fn do_exchange(
        &self,
        _request: Request<Streaming<FlightData>>,
    ) -> Result<Response<Self::DoExchangeStream>, Status> {
        unimplemented("DoExchange")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_is_idempotent() {
        let cases = [
            (Some("true"), "source.get_schemas", true),
            (Some(" True "), "cdc.get_status", true),
            (Some("false"), "source.get_schemas", false),
            (Some("yes"), "source.get_schemas", false),
            (None, "source.get_schemas", false),
            (Some("true"), "webhook.create", false),
            (Some("true"), "webhook.sync_events", false),
            (Some("true"), "webhook.delete", false),
            (Some("true"), "webhook.inputs_updated", false),
            (Some("true"), "cdc.setup_resources", false),
            (Some("true"), "cdc.cleanup_resources", false),
            (Some("true"), "cdc.recreate_stream", false),
            (Some("true"), "cdc.alter_tables", false),
        ];
        for (header, action, expected) in cases {
            let mut metadata = MetadataMap::new();
            if let Some(value) = header {
                metadata.insert(IDEMPOTENT, value.parse().unwrap());
            }
            assert_eq!(
                is_idempotent(&metadata, action),
                expected,
                "{header:?} {action}"
            );
        }
    }
}
