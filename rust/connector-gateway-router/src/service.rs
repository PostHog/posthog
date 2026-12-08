//! The Flight service: `DoAction` and `ListActions` pass through to a worker,
//! every other method answers `UNIMPLEMENTED`.
//!
//! Per call: size check, [`CallGate`], deadline, up to [`MAX_ATTEMPTS`]
//! [`attempt`]s, then the worker's stream is relayed with the deadline and the
//! response size limit applied to each item.

use std::collections::VecDeque;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use common_worker_routing::{WorkerId, WorkerRegistry};
use futures::Stream;
use metrics::{counter, histogram};
use prost::Message;
use tokio::sync::Notify;
use tokio::time::{timeout_at, Instant};
use tonic::codec::Streaming;
use tonic::metadata::{KeyAndValueRef, MetadataMap, MetadataValue};
use tonic::transport::Channel;
use tonic::{Code, Request, Response, Status};

use crate::attempt::{attempt, classify_stream_error, AttemptOutcome, BounceReason, Upstream};
use crate::contract;
use crate::deadline::DeadlinePolicy;
use crate::gate::{Admission, CallContext, CallGate, FlightMethod, OpenGate};
use crate::headers::{outgoing_metadata, ACTION};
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
                max: Duration::from_secs(110),
                margin: Duration::from_millis(50),
            },
            max_request_bytes: contract::MAX_REQUEST_BYTES,
            max_response_bytes: contract::MAX_RESPONSE_BYTES,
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
    ///
    /// Once an attempt may have run the call, the call stays possibly applied:
    /// a later bounce returns that earlier outcome, and a later worker error
    /// carries `x-connector-attempt: possibly_applied`.
    async fn forward<T, F, Fut>(&self, deadline: Instant, idempotent: bool, send: F) -> Forwarded<T>
    where
        F: Fn(FlightServiceClient<Channel>, Duration) -> Fut,
        Fut: std::future::Future<Output = Result<Response<Streaming<T>>, Status>>,
    {
        let mut tried: Vec<WorkerId> = Vec::with_capacity(MAX_ATTEMPTS);
        let mut outcome = attempt(&self.pool, deadline, &mut tried, &send).await;
        let mut earlier_possibly_applied: Option<AttemptOutcome<T>> = None;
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
            let previous = std::mem::replace(&mut outcome, next);
            if earlier_possibly_applied.is_none()
                && matches!(previous, AttemptOutcome::PossiblyApplied { .. })
            {
                earlier_possibly_applied = Some(previous);
            }
        }
        let may_have_run = earlier_possibly_applied.is_some();
        let outcome = match (outcome, earlier_possibly_applied) {
            (
                AttemptOutcome::Bounced {
                    reason: BounceReason::DeadlineExhausted,
                    ..
                },
                Some(AttemptOutcome::PossiblyApplied { worker, .. }),
            ) => AttemptOutcome::PossiblyApplied {
                worker,
                status: Status::deadline_exceeded("the worker did not answer before the deadline"),
            },
            (AttemptOutcome::Bounced { .. }, Some(earlier)) => earlier,
            (outcome, _) => outcome,
        };
        Forwarded {
            outcome,
            may_have_run,
        }
    }

    /// Forward the call and build the response in a task of its own, so a
    /// caller that goes away before the first result does not cancel the
    /// attempt. The response then has no reader, and the relay keeps the
    /// call's admission until the worker's stream ends or the deadline.
    #[allow(clippy::result_large_err)] // tonic's handler signature returns `Status`.
    async fn run_detached<T, F, Fut>(
        &self,
        call: CallRecord,
        admission: Admission,
        deadline: Instant,
        idempotent: bool,
        send: F,
    ) -> Result<Response<ResponseStream<T>>, Status>
    where
        T: Message + Send + 'static,
        F: Fn(FlightServiceClient<Channel>, Duration) -> Fut + Send + Sync + 'static,
        Fut: std::future::Future<Output = Result<Response<Streaming<T>>, Status>> + Send,
    {
        let router = self.clone();
        let task = tokio::spawn(async move {
            let forwarded = router.forward(deadline, idempotent, send).await;
            router.respond(forwarded, call, admission, deadline)
        });
        task.await
            .unwrap_or_else(|e| Err(Status::internal(format!("the call failed: {e}"))))
    }

    /// Turn the outcome of the forward into the caller's response.
    #[allow(clippy::result_large_err)] // tonic's handler signature returns `Status`.
    fn respond<T>(
        &self,
        forwarded: Forwarded<T>,
        call: CallRecord,
        admission: Admission,
        deadline: Instant,
    ) -> Result<Response<ResponseStream<T>>, Status>
    where
        T: Message + Send + 'static,
    {
        let Forwarded {
            outcome,
            may_have_run,
        } = forwarded;
        let label = outcome.label();
        match outcome {
            AttemptOutcome::Delivered(upstream) => {
                let relay = Relay {
                    upstream: Some(*upstream),
                    registry: Arc::clone(self.pool.registry()),
                    call,
                    deadline,
                    max_bytes: self.settings.max_response_bytes,
                    bytes: 0,
                };
                Ok(Response::new(relay.spawn(admission)))
            }
            AttemptOutcome::Refused { status, .. } => {
                call.finish(label);
                let status = worker_status(&status);
                Err(if may_have_run {
                    possibly_applied(status)
                } else {
                    status
                })
            }
            AttemptOutcome::Bounced { reason, .. } => {
                call.finish(label);
                Err(bounced_status(reason))
            }
            AttemptOutcome::PossiblyApplied { status, .. } => {
                call.finish(label);
                Err(possibly_applied(match status.code() {
                    Code::DeadlineExceeded => {
                        Status::deadline_exceeded("the worker did not answer before the deadline")
                    }
                    Code::ResourceExhausted => status,
                    _ => Status::unavailable("the call to the connector worker failed"),
                }))
            }
        }
    }
}

/// The outcome of a call's attempts, and whether an attempt before the last
/// one may have run it.
struct Forwarded<T> {
    outcome: AttemptOutcome<T>,
    may_have_run: bool,
}

/// Whether the call may go to another worker after `outcome`.
fn may_retry<T>(outcome: &AttemptOutcome<T>, idempotent: bool) -> bool {
    match outcome {
        AttemptOutcome::Delivered(_) | AttemptOutcome::Refused { .. } => false,
        // A bounce proves that no worker started the call: the connection
        // failed, the stream was refused, or the worker refused the call with
        // the refusal marker. So any action may go again. With no routable
        // worker there is nothing else to try.
        AttemptOutcome::Bounced { reason, .. } => {
            reason.retryable() && *reason != BounceReason::NoWorker
        }
        // A timed-out attempt has used up the deadline, and a response above
        // the size limit is as large on another worker.
        AttemptOutcome::PossiblyApplied { status, .. } => {
            idempotent
                && !matches!(
                    status.code(),
                    Code::DeadlineExceeded | Code::ResourceExhausted
                )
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
        BounceReason::WorkerDraining => Status::unavailable("the connector worker is draining"),
        BounceReason::DeadlineExhausted => {
            Status::deadline_exceeded("deadline passed before the call was sent")
        }
    };
    status
        .metadata_mut()
        .insert(ATTEMPT_HEADER, MetadataValue::from_static("bounced"));
    status
}

/// Marks an error the router made for a call it sent: the worker may have run
/// it.
fn possibly_applied(mut status: Status) -> Status {
    status.metadata_mut().insert(
        ATTEMPT_HEADER,
        MetadataValue::from_static("possibly_applied"),
    );
    status
}

/// Counts one call when it ends. A call dropped before it ends counts as
/// `cancelled`.
struct CallRecord {
    method: FlightMethod,
    action: &'static str,
    start: Instant,
    done: bool,
}

impl CallRecord {
    fn new(method: FlightMethod, action: &'static str, start: Instant) -> Self {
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
        counter!(REQUESTS_TOTAL, "method" => method, "action" => self.action, "outcome" => outcome)
            .increment(1);
        histogram!(REQUEST_DURATION_SECONDS, "method" => method, "action" => self.action, "outcome" => outcome)
            .record(self.start.elapsed().as_secs_f64());
    }
}

impl Drop for CallRecord {
    fn drop(&mut self) {
        self.record("cancelled");
    }
}

const GRPC_ENVELOPE_BYTES: usize = 5;

/// Items the relay may queue ahead of a caller that reads slowly. The relay
/// stops at the response size limit, which also bounds the queued bytes.
const RELAY_BUFFER: usize = 4;

/// Results queued between the relay task and the caller's response body.
struct Queue<T> {
    state: Mutex<QueueState<T>>,
    /// Wakes the response body when an item or the end arrives.
    readable: Notify,
    /// Wakes the relay when the response body takes an item or goes away.
    writable: Notify,
}

struct QueueState<T> {
    items: VecDeque<T>,
    end: QueueEnd,
    caller_gone: bool,
}

enum QueueEnd {
    Open,
    Done,
    Failed(Status),
    Reported,
}

impl<T> Queue<T> {
    fn new() -> Self {
        Self {
            state: Mutex::new(QueueState {
                items: VecDeque::new(),
                end: QueueEnd::Open,
                caller_gone: false,
            }),
            readable: Notify::new(),
            writable: Notify::new(),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, QueueState<T>> {
        self.state.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Queue an item once there is room. `false` when the caller went away.
    async fn push(&self, item: T) -> bool {
        let mut item = Some(item);
        loop {
            {
                let mut state = self.lock();
                if state.caller_gone {
                    return false;
                }
                if state.items.len() < RELAY_BUFFER {
                    state.items.extend(item.take());
                    drop(state);
                    self.readable.notify_one();
                    return true;
                }
            }
            self.writable.notified().await;
        }
    }

    /// Wait until the caller took every queued item, or went away.
    async fn drained(&self) {
        loop {
            {
                let state = self.lock();
                if state.items.is_empty() || state.caller_gone {
                    return;
                }
            }
            self.writable.notified().await;
        }
    }

    async fn caller_gone(&self) {
        while !self.lock().caller_gone {
            self.writable.notified().await;
        }
    }

    /// End the stream. A failure drops the queued items, so a caller that
    /// stopped reading holds no results past the end.
    fn finish(&self, failure: Option<Status>) {
        let mut state = self.lock();
        state.end = match failure {
            Some(status) => {
                state.items.clear();
                QueueEnd::Failed(status)
            }
            None => QueueEnd::Done,
        };
        drop(state);
        self.readable.notify_one();
    }
}

/// The caller's response body. It holds no [`Admission`]: the relay holds
/// it until the caller has read every result or the deadline passes, so a
/// caller that stops reading cannot keep its team's slot past the deadline.
struct ResponseBody<T> {
    queue: Arc<Queue<T>>,
}

impl<T> ResponseBody<T> {
    async fn next(&self) -> Option<Result<T, Status>> {
        loop {
            {
                let mut state = self.queue.lock();
                if let Some(item) = state.items.pop_front() {
                    drop(state);
                    self.queue.writable.notify_one();
                    return Some(Ok(item));
                }
                match std::mem::replace(&mut state.end, QueueEnd::Reported) {
                    QueueEnd::Open => state.end = QueueEnd::Open,
                    QueueEnd::Failed(status) => return Some(Err(status)),
                    QueueEnd::Done | QueueEnd::Reported => return None,
                }
            }
            self.queue.readable.notified().await;
        }
    }
}

impl<T> Drop for ResponseBody<T> {
    fn drop(&mut self) {
        let mut state = self.queue.lock();
        state.caller_gone = true;
        state.items.clear();
        drop(state);
        self.queue.writable.notify_one();
    }
}

/// Relays a worker's stream to the caller. Runs in its own task, so the
/// deadline still ends the call, frees the worker and drops the queued
/// results when the caller stops reading.
struct Relay<T> {
    /// `None` once the relay has ended, which also releases the worker.
    upstream: Option<Upstream<T>>,
    registry: Arc<WorkerRegistry>,
    call: CallRecord,
    deadline: Instant,
    max_bytes: usize,
    bytes: usize,
}

impl<T> Relay<T>
where
    T: Message + Send + 'static,
{
    fn spawn(self, admission: Admission) -> ResponseStream<T> {
        let queue = Arc::new(Queue::new());
        tokio::spawn(self.run(Arc::clone(&queue), admission));
        let body = ResponseBody { queue };
        Box::pin(futures::stream::unfold(body, |body| async move {
            let item = body.next().await?;
            Some((item, body))
        }))
    }

    /// Holds `_admission` until the relay ends.
    async fn run(mut self, queue: Arc<Queue<T>>, _admission: Admission) {
        loop {
            let next = tokio::select! {
                next = self.next_item() => next,
                () = queue.caller_gone() => return self.abandon().await,
            };
            let item = match next {
                None => {
                    // The worker is done and released. The deadline holds
                    // until the caller has read every result, and the call
                    // counts as `ok` only then.
                    return match timeout_at(self.deadline, queue.drained()).await {
                        Ok(()) if queue.lock().caller_gone => self.end("cancelled", false),
                        Ok(()) => {
                            self.end("ok", false);
                            queue.finish(None)
                        }
                        Err(_) => {
                            self.end("deadline_exceeded", false);
                            queue.finish(Some(possibly_applied(Status::deadline_exceeded(
                                "the caller did not read the response before the deadline",
                            ))))
                        }
                    };
                }
                Some(Err(status)) => return queue.finish(Some(status)),
                Some(Ok(item)) => item,
            };
            match timeout_at(self.deadline, queue.push(item)).await {
                Ok(true) => {}
                Ok(false) => return self.abandon().await,
                Err(_) => {
                    self.end("deadline_exceeded", false);
                    return queue.finish(Some(possibly_applied(Status::deadline_exceeded(
                        "the caller did not read the response before the deadline",
                    ))));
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
                    return Some(Err(possibly_applied(Status::deadline_exceeded(
                        "the worker did not finish before the deadline",
                    ))));
                }
            }
        } else {
            Ok(None)
        };

        match next {
            Ok(Some(item)) => {
                // The 5-byte gRPC envelope counts too, so empty results use budget.
                self.bytes += item.encoded_len() + GRPC_ENVELOPE_BYTES;
                if self.bytes > self.max_bytes {
                    self.end("response_too_large", false);
                    return Some(Err(possibly_applied(Status::resource_exhausted(format!(
                        "the response is above the {} byte limit",
                        self.max_bytes
                    )))));
                }
                Some(Ok(item))
            }
            Ok(None) => {
                // The call is counted once the caller has read the results.
                self.release_worker(false);
                None
            }
            Err(status) => {
                let (outcome, worker_error) = classify_stream_error(&status);
                self.end(outcome, worker_error);
                Some(Err(match outcome {
                    "deadline_exceeded" => possibly_applied(Status::deadline_exceeded(
                        "the worker did not finish before the deadline",
                    )),
                    "response_too_large" => possibly_applied(Status::resource_exhausted(
                        "a response message is above the size limit",
                    )),
                    "possibly_applied" => possibly_applied(Status::unavailable(
                        "the call to the connector worker failed",
                    )),
                    _ => worker_status(&status),
                }))
            }
        }
    }

    /// The caller went away. The worker may still run the call, so read and
    /// drop its results until its stream ends or the deadline passes. Only
    /// then the relay frees the worker and the call's admission.
    ///
    /// The results it drops count against the response limit too. Above it,
    /// the relay stops reading and frees the worker, but keeps the admission
    /// until the deadline, because the worker may still run the call.
    async fn abandon(&mut self) {
        let max_bytes = self.max_bytes;
        let mut bytes = self.bytes;
        let mut over_limit = false;
        if let Some(rest) = self.upstream.as_mut().and_then(|u| u.rest.as_mut()) {
            let drain = async {
                while let Ok(Some(item)) = rest.message().await {
                    bytes += item.encoded_len() + GRPC_ENVELOPE_BYTES;
                    if bytes > max_bytes {
                        return true;
                    }
                }
                false
            };
            over_limit = timeout_at(self.deadline, drain).await.unwrap_or(false);
        }
        self.bytes = bytes;
        if over_limit {
            self.end("response_too_large", false);
            tokio::time::sleep_until(self.deadline).await;
            return;
        }
        self.end("cancelled", false);
    }

    /// Report the worker's outcome to the registry and release the worker.
    /// Runs once; later calls do nothing.
    fn release_worker(&mut self, worker_error: bool) {
        if let Some(upstream) = self.upstream.take() {
            let lease: &Lease = &upstream.lease;
            self.registry.record_outcome(lease.worker(), worker_error);
        }
    }

    /// End the relay: release the worker if that has not happened, and count
    /// the call.
    fn end(&mut self, outcome: &'static str, worker_error: bool) {
        self.release_worker(worker_error);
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
        // The Flight action type is what the worker runs; the header is the
        // fallback when the type is not a known action.
        let label = action_label([Some(action.r#type.as_str()), header_action]);
        let call = CallRecord::new(FlightMethod::DoAction, label, start);

        if action.body.len() > self.settings.max_request_bytes {
            call.finish("request_too_large");
            return Err(Status::invalid_argument(format!(
                "the request body is {} bytes, above the {} byte limit",
                action.body.len(),
                self.settings.max_request_bytes
            )));
        }

        // An action that the contract table does not list never reaches a
        // worker. This check reads no body.
        let Some(spec) = contract::action_spec(&action.r#type) else {
            call.finish("bad_request");
            return Err(Status::invalid_argument(format!(
                "unknown connector action {:?}",
                action.r#type
            )));
        };
        if let Some(header) = header_action.filter(|h| contract::action_spec(h).is_none()) {
            call.finish("bad_request");
            return Err(Status::invalid_argument(format!(
                "unknown connector action {header:?} in {ACTION}"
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
        // The router parses the body only after the gate has checked the
        // token and the body hash, so an unauthenticated body never reaches
        // the JSON parser. Dropping the admission frees the team's slot.
        if let Err(error) = contract::check_version(&action.body) {
            call.finish("bad_request");
            return Err(Status::invalid_argument(error.message()));
        }

        // The action's default budget when the caller sends none, and never
        // more than the action's hard cap.
        let deadline = self
            .settings
            .deadline
            .for_action(spec)
            .deadline(start, &metadata);
        // The contract decides for the action that the gate verified. The
        // unsigned `x-connector-idempotent: false` can only lower it.
        let idempotent = admission
            .verified_action()
            .and_then(contract::action_spec)
            .is_some_and(|spec| contract::is_idempotent(spec, &metadata));
        self.run_detached(
            call,
            admission,
            deadline,
            idempotent,
            move |mut client, remaining| {
                let mut request = Request::new(action.clone());
                *request.metadata_mut() = outgoing_metadata(&metadata, remaining);
                request.set_timeout(remaining);
                async move { client.do_action(request).await }
            },
        )
        .await
    }

    async fn list_actions(
        &self,
        request: Request<Empty>,
    ) -> Result<Response<Self::ListActionsStream>, Status> {
        let start = Instant::now();
        let metadata = request.into_parts().0;
        let call = CallRecord::new(FlightMethod::ListActions, "unknown", start);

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
        self.run_detached(
            call,
            admission,
            deadline,
            true,
            move |mut client, remaining| {
                let mut request = Request::new(Empty {});
                *request.metadata_mut() = outgoing_metadata(&metadata, remaining);
                request.set_timeout(remaining);
                async move { client.list_actions(request).await }
            },
        )
        .await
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
