from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from products.exports.backend.temporal.recording_render import RECORDING_RENDER_ACTIVITIES

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            activities=tuple(RECORDING_RENDER_ACTIVITIES),
        ),
    ),
)
