//! The hook that admits a call before the router forwards it.
//!
//! `admit` runs once per call, after the size check and before the worker is
//! picked. The [`Admission`] it returns lives until the response stream ends,
//! so a limit releases its slot when the [`Admission`] is dropped.
//!
//! [`TokenGate`] is the production gate: it checks the call's token and takes
//! a slot of the team's concurrency cap. [`OpenGate`] admits every call.

use std::any::Any;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use async_trait::async_trait;
use metrics::counter;
use tonic::metadata::{MetadataMap, MetadataValue};
use tonic::Status;
use tracing::warn;

use crate::auth::{bearer_token, body_sha256, AuthFailure, RequestClaims, TokenVerifier};
use crate::contract::LIST_ACTIONS_SCOPE;
use crate::headers::{ACTION, AUTHORIZATION, REQUEST_ID};
use crate::limits::TeamLimits;
use crate::metrics::{AUTH_FAILURES_TOTAL, CAP_REJECTIONS_TOTAL};
use crate::service::ATTEMPT_HEADER;

/// The Flight method of a call.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FlightMethod {
    DoAction,
    ListActions,
}

impl FlightMethod {
    pub fn as_str(self) -> &'static str {
        match self {
            FlightMethod::DoAction => "do_action",
            FlightMethod::ListActions => "list_actions",
        }
    }
}

/// What a gate can see of a call: the method, the caller's metadata, and for
/// `DoAction` the Flight action type and the body bytes. A gate may hash the
/// body, but the router never parses it.
pub struct CallContext<'a> {
    pub method: FlightMethod,
    pub metadata: &'a MetadataMap,
    pub action_type: Option<&'a str>,
    pub body: Option<&'a [u8]>,
}

/// Held for the whole call. Whatever the gate puts in it is dropped when the
/// call ends, for example a permit of a per-team limit.
///
/// It also carries the action the gate verified, if any. Only a verified
/// action can make a call idempotent, so a gate that checks nothing makes
/// every call non-idempotent.
#[derive(Default)]
pub struct Admission {
    _held: Option<Box<dyn Any + Send + Sync>>,
    verified_action: Option<String>,
}

impl Admission {
    /// An admission that holds nothing.
    pub fn open() -> Self {
        Self::default()
    }

    /// An admission that holds `value` until the call ends.
    pub fn holding(value: impl Any + Send + Sync) -> Self {
        Self {
            _held: Some(Box::new(value)),
            verified_action: None,
        }
    }

    /// The same admission, for a call whose action the gate verified.
    pub fn for_verified_action(mut self, action: String) -> Self {
        self.verified_action = Some(action);
        self
    }

    /// The action the gate verified, for example from a signed token.
    pub fn verified_action(&self) -> Option<&str> {
        self.verified_action.as_deref()
    }
}

/// Decides whether a call may go to a worker. An `Err` is returned to the
/// caller as is, and the call counts with outcome `rejected`.
#[async_trait]
pub trait CallGate: Send + Sync + 'static {
    async fn admit(&self, call: &CallContext<'_>) -> Result<Admission, Status>;
}

/// Admits every call.
pub struct OpenGate;

#[async_trait]
impl CallGate for OpenGate {
    async fn admit(&self, _call: &CallContext<'_>) -> Result<Admission, Status> {
        Ok(Admission::open())
    }
}

/// Whether to log a cap rejection: at most once a second, because a caller at
/// its cap can send rejected calls as fast as it likes.
/// `connector_router_cap_rejections_total` counts every rejection.
fn cap_warning_due() -> bool {
    static LAST_WARNING_SECS: AtomicU64 = AtomicU64::new(0);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    let last = LAST_WARNING_SECS.load(Ordering::Relaxed);
    now > last
        && LAST_WARNING_SECS
            .compare_exchange(last, now, Ordering::Relaxed, Ordering::Relaxed)
            .is_ok()
}

/// Checks the call's token, then takes a slot of its team's cap.
///
/// A token that fails any check gets `UNAUTHENTICATED`, and a team at its cap
/// gets `RESOURCE_EXHAUSTED` with `x-connector-attempt: bounced`, because no
/// worker saw the call. Neither reaches a worker.
pub struct TokenGate {
    verifier: TokenVerifier,
    limits: Arc<TeamLimits>,
}

impl TokenGate {
    pub fn new(verifier: TokenVerifier, limits: Arc<TeamLimits>) -> Self {
        Self { verifier, limits }
    }

    /// The token's claims, when the token is valid and was minted for this
    /// call: its action, request id and body.
    pub fn authenticate(&self, call: &CallContext<'_>) -> Result<RequestClaims, AuthFailure> {
        // The router forwards every value of these headers, so a second value
        // could make the worker read another one than the router checked.
        for name in [AUTHORIZATION, ACTION, REQUEST_ID] {
            if call.metadata.get_all(name).iter().nth(1).is_some() {
                return Err(AuthFailure::DuplicateHeader);
            }
        }
        let header = |name: &str| call.metadata.get(name).and_then(|v| v.to_str().ok());
        let token = bearer_token(header(AUTHORIZATION))?;
        let claims = self.verifier.verify(token)?;
        if call.method == FlightMethod::ListActions {
            // `ListActions` has no request id or body to pin, so it needs a
            // token minted for listing, not one minted for an action.
            if claims.action != LIST_ACTIONS_SCOPE {
                return Err(AuthFailure::ActionMismatch);
            }
            return Ok(claims);
        }
        // The router routes on the header and the worker runs the action type,
        // so both must name the action the token was minted for.
        if header(ACTION) != Some(claims.action.as_str())
            || call.action_type != Some(claims.action.as_str())
        {
            return Err(AuthFailure::ActionMismatch);
        }
        if header(REQUEST_ID) != Some(claims.request_id.as_str()) {
            return Err(AuthFailure::RequestIdMismatch);
        }
        if body_sha256(call.body.unwrap_or_default()) != claims.body_sha256 {
            return Err(AuthFailure::BodyMismatch);
        }
        Ok(claims)
    }
}

#[async_trait]
impl CallGate for TokenGate {
    async fn admit(&self, call: &CallContext<'_>) -> Result<Admission, Status> {
        let claims = self.authenticate(call).map_err(|failure| {
            counter!(AUTH_FAILURES_TOTAL, "reason" => failure.as_str()).increment(1);
            Status::unauthenticated(failure.message())
        })?;
        let Some(permit) = self.limits.try_acquire(claims.team_id) else {
            counter!(CAP_REJECTIONS_TOTAL).increment(1);
            if cap_warning_due() {
                let cap = self.limits.cap(claims.team_id);
                warn!(
                    team_id = claims.team_id,
                    cap, "team is at its concurrency cap (at most one warning a second)"
                );
            }
            let mut status = Status::resource_exhausted(
                "the team has too many connector calls in flight, retry later",
            );
            status
                .metadata_mut()
                .insert(ATTEMPT_HEADER, MetadataValue::from_static("bounced"));
            return Err(status);
        };
        Ok(Admission::holding(permit).for_verified_action(claims.action))
    }
}
