//! Worker discovery, health, and routing for a service that spreads requests
//! over a pool of worker pods.
//!
//! - [`worker_registry`]: the [`WorkerRegistry`] tracks each worker's health
//!   (active probe plus passive outlier detection) and drains workers that
//!   leave the pool.
//! - [`discovery`]: keeps the registry's membership in sync with a static
//!   list or a Kubernetes Service's EndpointSlices.
//! - [`routing`] and [`aperture`]: pure worker selection, weighted
//!   power-of-two-choices over candidates, optionally narrowed to this
//!   replica's slice of the worker ring.
//!
//! The crate does not own the per-worker transport. The caller keeps its own
//! client per [`WorkerId`], reports send outcomes with
//! [`WorkerRegistry::record_outcome`], drops the client when
//! [`WorkerRegistry::reap_drained`] removes the worker, and plugs in its own
//! [`HealthProbe`] when workers don't serve HTTP `/_ready`.

pub mod aperture;
pub mod discovery;
pub mod metric_names;
pub mod probe;
pub mod routing;
pub mod worker_registry;

pub use discovery::{
    reconcile_membership, DiscoveryMode, EndpointSliceDiscovery, StaticDiscovery, WorkerDiscovery,
};
pub use metric_names::MetricNames;
pub use probe::{HealthProbe, HttpReadyProbe};
pub use routing::{Candidate, Router, RoutingStrategy, WorkerLoad};
pub use worker_registry::{
    HealthConfig, MembershipChange, RegistryObserver, RegistrySettings, WorkerHealthSnapshot,
    WorkerId, WorkerRegistry, WorkerState,
};
