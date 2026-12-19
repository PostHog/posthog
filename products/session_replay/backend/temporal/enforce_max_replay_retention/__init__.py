from products.session_replay.backend.temporal.enforce_max_replay_retention.activities import (
    enforce_max_replay_retention,
)
from products.session_replay.backend.temporal.enforce_max_replay_retention.workflow import (
    EnforceMaxReplayRetentionWorkflow,
)

ENFORCE_MAX_REPLAY_RETENTION_WORKFLOWS = [
    EnforceMaxReplayRetentionWorkflow,
]

ENFORCE_MAX_REPLAY_RETENTION_ACTIVITIES = [enforce_max_replay_retention]
