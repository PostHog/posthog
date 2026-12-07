//! The hook that admits a call before the router forwards it.
//!
//! The router itself passes every call through ([`OpenGate`]). Token checks
//! and per-team limits plug in here as a [`CallGate`]: `admit` runs once per
//! call, after the size check and before the worker is picked, and the
//! [`Admission`] it returns lives until the response stream ends, so a limit
//! can release its slot when the [`Admission`] is dropped.

use std::any::Any;

use async_trait::async_trait;
use tonic::metadata::MetadataMap;
use tonic::Status;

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
/// `DoAction` the Flight action type. Never the body.
pub struct CallContext<'a> {
    pub method: FlightMethod,
    pub metadata: &'a MetadataMap,
    pub action_type: Option<&'a str>,
}

/// Held for the whole call. Whatever the gate puts in it is dropped when the
/// call ends, for example a permit of a per-team limit.
#[derive(Default)]
pub struct Admission {
    _held: Option<Box<dyn Any + Send + Sync>>,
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
        }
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
