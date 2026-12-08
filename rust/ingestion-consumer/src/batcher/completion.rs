// @hierarchy batcher-api

use common_kafka_consumer::GroupCompletion;
use tokio::sync::mpsc;

use crate::types::RevokeId;

pub enum BatcherCompletion {
    /// One partition and generation of a settled request.
    Group(GroupCompletion),
    Drained(RevokeId),
}

/// The batcher's output channels, held by the consumer loop.
pub struct BatcherOutputs {
    pub completions: mpsc::UnboundedReceiver<BatcherCompletion>,
    /// Fatal orchestration failures.
    pub errors: mpsc::UnboundedReceiver<String>,
}

pub(crate) fn make_batch_id() -> String {
    let ts = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let rand: u32 = rand::random();
    format!("{ts:x}-{rand:08x}")
}
