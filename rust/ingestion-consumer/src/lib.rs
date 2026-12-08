// @hierarchy app

pub mod aperture;
pub mod batcher;
pub mod charge_limit;
mod commit_pacer;
mod committer;
pub mod config;
pub mod consumer;
pub mod debug_recorder;
pub mod discovery;
pub mod grpc_transport;
pub mod kafka_stats;
pub mod ledger_rejection;
pub mod order_sentinel;
pub mod partition_budget;
mod polling;
pub mod readiness;
pub mod rebalance;
pub mod routing;
mod settlement;
pub mod startup_gate;
pub mod transport;
pub mod types;
pub mod worker_registry;
