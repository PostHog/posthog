//! Arrow Flight router in front of the connector-gateway worker pods.
//!
//! Callers send `DoAction` and `ListActions` to the router's Service. The router
//! discovers worker pods from the worker Service's EndpointSlices, picks one per
//! call with weighted power-of-two-choices on in-flight calls per slot, and
//! passes the call through. It hashes the request body to check the token, but
//! never parses it.
//!
//! - [`service`]: the Flight service, the per-call flow and the retries.
//! - [`attempt`]: one forward to one worker, and its classification.
//! - [`gate`]: the hook that admits or refuses a call before it is forwarded.
//! - [`auth`] and [`limits`]: the token check and the per-team cap.
//! - [`pool`]: the per-worker clients and in-flight counts.
//! - [`deadline`] and [`headers`]: what the router reads from and sends in metadata.
//! - [`startup`]: the gate and TLS the router needs before it serves.

pub mod attempt;
pub mod auth;
pub mod config;
pub mod contract;
pub mod deadline;
pub mod gate;
pub mod grpc_labels;
pub mod headers;
pub mod limits;
pub mod metrics;
pub mod pool;
pub mod probe;
pub mod service;
pub mod startup;
pub mod tls;

/// The Arrow Flight protocol, generated from `protos/Flight.proto`.
#[allow(clippy::all)]
pub mod proto {
    tonic::include_proto!("arrow.flight.protocol");
}
