//! One forward of a call to one worker, and what it tells the caller about
//! whether the worker ran it.
//!
//! An attempt picks a worker, sends the call, and waits for the first item of
//! the response stream (or the end of the stream, or an error). Only then does
//! the router reply to the caller, so a retry policy can still send a
//! [`AttemptOutcome::Bounced`] call to another worker.

use std::error::Error as StdError;
use std::future::Future;
use std::time::Duration;

use common_worker_routing::WorkerId;
use tokio::time::{timeout_at, Instant};
use tonic::codec::Streaming;
use tonic::transport::Channel;
use tonic::{Code, Response, Status};

use crate::pool::{Lease, WorkerPool};
use crate::proto::flight_service_client::FlightServiceClient;

/// Why a call did not reach a worker that could run it. The worker did not
/// start it, so it is safe to send again unless [`BounceReason::retryable`]
/// says the time is up.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BounceReason {
    /// No worker is routable.
    NoWorker,
    /// The connection to the worker failed, for example it was refused.
    ConnectFailed,
    /// The worker's HTTP/2 server refused the stream (`REFUSED_STREAM`), which
    /// guarantees it did not process the call.
    StreamRefused,
    /// The worker answered `RESOURCE_EXHAUSTED`: all its slots are busy.
    WorkerBusy,
    /// The worker answered `UNAVAILABLE`: it is draining, or busy. pyarrow
    /// has no exception that maps to `RESOURCE_EXHAUSTED`, so a pyarrow worker
    /// signals both with `FlightUnavailableError`.
    WorkerUnavailable,
    /// The deadline passed before the call was sent.
    DeadlineExhausted,
}

impl BounceReason {
    pub fn as_str(self) -> &'static str {
        match self {
            BounceReason::NoWorker => "bounced_no_worker",
            BounceReason::ConnectFailed => "bounced_connect_failed",
            BounceReason::StreamRefused => "bounced_stream_refused",
            BounceReason::WorkerBusy => "bounced_worker_busy",
            BounceReason::WorkerUnavailable => "bounced_worker_unavailable",
            BounceReason::DeadlineExhausted => "bounced_deadline_exhausted",
        }
    }

    /// Whether another attempt can still help.
    pub fn retryable(self) -> bool {
        !matches!(self, BounceReason::DeadlineExhausted)
    }
}

/// A worker's response: the first item, the rest of the stream, and the
/// claim on the worker, which counts as in flight until it is dropped.
pub struct Upstream<T> {
    pub first: Option<T>,
    pub rest: Option<Streaming<T>>,
    pub lease: Lease,
}

impl<T> Upstream<T> {
    pub fn worker(&self) -> &WorkerId {
        self.lease.worker()
    }
}

/// What one attempt did.
pub enum AttemptOutcome<T> {
    /// The worker took the call and answered with a stream.
    Delivered(Box<Upstream<T>>),
    /// The worker took the call and answered with an error status.
    Refused { worker: WorkerId, status: Status },
    /// No worker started the call.
    Bounced {
        reason: BounceReason,
        status: Status,
    },
    /// The call was sent, but the router cannot tell whether the worker ran
    /// it: the connection broke, or the deadline passed, after the send.
    PossiblyApplied { worker: WorkerId, status: Status },
}

impl<T> AttemptOutcome<T> {
    /// The outcome label of the attempt for metrics.
    pub fn label(&self) -> &'static str {
        match self {
            AttemptOutcome::Delivered(_) => "ok",
            AttemptOutcome::Refused { .. } => "worker_error",
            AttemptOutcome::Bounced { reason, .. } => reason.as_str(),
            AttemptOutcome::PossiblyApplied { status, .. }
                if status.code() == Code::DeadlineExceeded =>
            {
                "deadline_exceeded"
            }
            AttemptOutcome::PossiblyApplied { .. } => "possibly_applied",
        }
    }
}

/// How the router reads an error from a worker call.
enum ErrorClass {
    Bounced(BounceReason),
    /// The router's own `grpc-timeout` on the outgoing call fired.
    TimedOut,
    PossiblyApplied,
    Refused,
}

/// Sort an error status from a worker call.
///
/// - A status that tonic built from a connect error: the call was not sent.
/// - One built from an expired `grpc-timeout`: the deadline passed.
/// - One built from an HTTP/2 `REFUSED_STREAM`: the worker did not process it.
/// - Any other status with a transport error as its source: the connection
///   broke after the send.
/// - A status the worker sent: `RESOURCE_EXHAUSTED` means busy and
///   `UNAVAILABLE` means busy or draining; the worker rejects those before
///   it starts the call. Every other code is the worker's answer.
fn classify(status: &Status) -> ErrorClass {
    match status.source() {
        Some(source) if source_chain_has::<tonic::ConnectError>(source) => {
            ErrorClass::Bounced(BounceReason::ConnectFailed)
        }
        Some(source) if source_chain_has::<tonic::TimeoutExpired>(source) => ErrorClass::TimedOut,
        Some(source) if is_refused_stream(source) => {
            ErrorClass::Bounced(BounceReason::StreamRefused)
        }
        Some(_) => ErrorClass::PossiblyApplied,
        None => match status.code() {
            Code::ResourceExhausted => ErrorClass::Bounced(BounceReason::WorkerBusy),
            Code::Unavailable => ErrorClass::Bounced(BounceReason::WorkerUnavailable),
            _ => ErrorClass::Refused,
        },
    }
}

/// For an error in the middle of a delivered stream: the outcome label, and
/// whether it counts against the worker's health.
pub(crate) fn classify_stream_error(status: &Status) -> (&'static str, bool) {
    let class = classify(status);
    let label = match class {
        ErrorClass::TimedOut => "deadline_exceeded",
        _ if status.source().is_some() => "possibly_applied",
        _ => "worker_error",
    };
    (label, is_worker_error(&class, status))
}

fn is_refused_stream(error: &(dyn StdError + 'static)) -> bool {
    let mut next = Some(error);
    while let Some(e) = next {
        if let Some(h2_error) = e.downcast_ref::<h2::Error>() {
            return h2_error.reason() == Some(h2::Reason::REFUSED_STREAM);
        }
        next = e.source();
    }
    false
}

fn source_chain_has<E: StdError + 'static>(error: &(dyn StdError + 'static)) -> bool {
    let mut next = Some(error);
    while let Some(e) = next {
        if e.downcast_ref::<E>().is_some() {
            return true;
        }
        next = e.source();
    }
    false
}

/// Whether the worker is at fault, for the registry's passive health signal.
/// Busy, draining and timed-out calls are not the worker's fault.
fn is_worker_error(class: &ErrorClass, status: &Status) -> bool {
    match class {
        ErrorClass::Bounced(reason) => *reason == BounceReason::ConnectFailed,
        // A worker that refuses streams is shutting down; probes and discovery
        // take it out of the pool.
        ErrorClass::TimedOut => false,
        ErrorClass::PossiblyApplied => true,
        ErrorClass::Refused => matches!(
            status.code(),
            Code::Unknown | Code::Internal | Code::DataLoss
        ),
    }
}

/// Make one attempt on a worker that is not in `tried`, and add that worker
/// to `tried`.
///
/// `send` receives the worker's client and the time left before `deadline`,
/// and makes the call. The registry learns the outcome here, except for a
/// delivered stream, whose outcome the relay reports when the stream ends.
pub async fn attempt<T, F, Fut>(
    pool: &WorkerPool,
    deadline: Instant,
    tried: &mut Vec<WorkerId>,
    send: F,
) -> AttemptOutcome<T>
where
    F: FnOnce(FlightServiceClient<Channel>, Duration) -> Fut,
    Fut: Future<Output = Result<Response<Streaming<T>>, Status>>,
{
    let Some(lease) = pool.pick_excluding(tried) else {
        return AttemptOutcome::Bounced {
            reason: BounceReason::NoWorker,
            status: Status::unavailable("no connector worker is available"),
        };
    };
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return AttemptOutcome::Bounced {
            reason: BounceReason::DeadlineExhausted,
            status: Status::deadline_exceeded("deadline passed before the call was sent"),
        };
    }

    let worker = lease.worker().clone();
    tried.push(worker.clone());
    let registry = pool.registry();
    let timed_out = || {
        registry.record_outcome(&worker, false);
        AttemptOutcome::PossiblyApplied {
            worker: worker.clone(),
            status: Status::deadline_exceeded("the worker did not answer before the deadline"),
        }
    };
    let on_error = |status: Status| {
        let class = classify(&status);
        if matches!(class, ErrorClass::TimedOut) {
            return timed_out();
        }
        registry.record_outcome(&worker, is_worker_error(&class, &status));
        match class {
            ErrorClass::TimedOut => unreachable!("handled above"),
            ErrorClass::Bounced(reason) => AttemptOutcome::Bounced { reason, status },
            ErrorClass::PossiblyApplied => AttemptOutcome::PossiblyApplied {
                worker: worker.clone(),
                status,
            },
            ErrorClass::Refused => AttemptOutcome::Refused {
                worker: worker.clone(),
                status,
            },
        }
    };
    let response = match timeout_at(deadline, send(lease.client(), remaining)).await {
        Err(_) => return timed_out(),
        Ok(Err(status)) => return on_error(status),
        Ok(Ok(response)) => response,
    };
    let mut rest = response.into_inner();
    match timeout_at(deadline, rest.message()).await {
        Err(_) => timed_out(),
        Ok(Err(status)) => on_error(status),
        Ok(Ok(Some(first))) => AttemptOutcome::Delivered(Box::new(Upstream {
            first: Some(first),
            rest: Some(rest),
            lease,
        })),
        Ok(Ok(None)) => AttemptOutcome::Delivered(Box::new(Upstream {
            first: None,
            rest: None,
            lease,
        })),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_classify_worker_statuses() {
        let cases = [
            (Code::ResourceExhausted, "bounced_worker_busy", false),
            (Code::Unavailable, "bounced_worker_unavailable", false),
            (Code::InvalidArgument, "refused", false),
            (Code::Unauthenticated, "refused", false),
            (Code::DeadlineExceeded, "refused", false),
            (Code::Internal, "refused", true),
            (Code::Unknown, "refused", true),
        ];
        for (code, expected, worker_error) in cases {
            let status = Status::new(code, "x");
            let class = classify(&status);
            let label = match &class {
                ErrorClass::Bounced(reason) => reason.as_str(),
                ErrorClass::TimedOut => "timed_out",
                ErrorClass::PossiblyApplied => "possibly_applied",
                ErrorClass::Refused => "refused",
            };
            assert_eq!(label, expected, "{code:?}");
            assert_eq!(is_worker_error(&class, &status), worker_error, "{code:?}");
        }
    }

    #[test]
    fn test_classify_transport_errors() {
        let connect = Status::from_error(Box::new(tonic::ConnectError(Box::new(
            std::io::Error::from(std::io::ErrorKind::ConnectionRefused),
        ))));
        assert_eq!(connect.code(), Code::Unavailable);
        assert!(matches!(
            classify(&connect),
            ErrorClass::Bounced(BounceReason::ConnectFailed)
        ));

        let reset = Status::from_error(Box::new(std::io::Error::from(
            std::io::ErrorKind::ConnectionReset,
        )));
        assert!(reset.source().is_some());
        assert!(matches!(classify(&reset), ErrorClass::PossiblyApplied));

        let refused = Status::from_error(Box::new(h2::Error::from(h2::Reason::REFUSED_STREAM)));
        assert!(matches!(
            classify(&refused),
            ErrorClass::Bounced(BounceReason::StreamRefused)
        ));

        let expired = Status::from_error(Box::new(tonic::TimeoutExpired(())));
        assert!(matches!(classify(&expired), ErrorClass::TimedOut));
    }
}
