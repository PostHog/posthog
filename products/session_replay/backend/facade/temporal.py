from posthog.temporal.common.registration import HistogramSpec, QueueBinding, TemporalRegistration

from products.session_replay.backend.temporal.count_playlist_items import (
    COUNT_PLAYLIST_ITEMS_ACTIVITIES,
    COUNT_PLAYLIST_ITEMS_WORKFLOWS,
)
from products.session_replay.backend.temporal.delete_recordings import (
    DELETE_RECORDINGS_ACTIVITIES,
    DELETE_RECORDINGS_WORKFLOWS,
)
from products.session_replay.backend.temporal.delete_recordings.metrics import (
    DELETE_RECORDINGS_LATENCY_HISTOGRAM_BUCKETS,
    DELETE_RECORDINGS_LATENCY_HISTOGRAM_METRICS,
    DeleteRecordingsMetricsInterceptor,
)
from products.session_replay.backend.temporal.enforce_max_replay_retention import (
    ENFORCE_MAX_REPLAY_RETENTION_ACTIVITIES,
    ENFORCE_MAX_REPLAY_RETENTION_WORKFLOWS,
)
from products.session_replay.backend.temporal.export_recordings import (
    EXPORT_RECORDINGS_ACTIVITIES,
    EXPORT_RECORDINGS_WORKFLOWS,
)
from products.session_replay.backend.temporal.rasterize_recording import (
    RASTERIZE_RECORDING_ACTIVITIES,
    RASTERIZE_RECORDING_WORKFLOWS,
)
from products.session_replay.backend.temporal.replay_count_metrics import (
    REPLAY_COUNT_METRICS_ACTIVITIES,
    REPLAY_COUNT_METRICS_WORKFLOWS,
)
from products.session_replay.backend.temporal.schedules import (
    create_count_all_playlists_schedule,
    create_enforce_max_replay_retention_schedule,
    create_replay_count_metrics_schedule,
)

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(COUNT_PLAYLIST_ITEMS_WORKFLOWS),
            activities=tuple(COUNT_PLAYLIST_ITEMS_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(DELETE_RECORDINGS_WORKFLOWS),
            activities=tuple(DELETE_RECORDINGS_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(ENFORCE_MAX_REPLAY_RETENTION_WORKFLOWS),
            activities=tuple(ENFORCE_MAX_REPLAY_RETENTION_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(EXPORT_RECORDINGS_WORKFLOWS),
            activities=tuple(EXPORT_RECORDINGS_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(RASTERIZE_RECORDING_WORKFLOWS),
            activities=tuple(RASTERIZE_RECORDING_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SESSION_REPLAY_TASK_QUEUE",
            workflows=tuple(REPLAY_COUNT_METRICS_WORKFLOWS),
            activities=tuple(REPLAY_COUNT_METRICS_ACTIVITIES),
        ),
    ),
    interceptors=(DeleteRecordingsMetricsInterceptor,),
    histograms=(
        *HistogramSpec.for_metrics(
            DELETE_RECORDINGS_LATENCY_HISTOGRAM_METRICS, DELETE_RECORDINGS_LATENCY_HISTOGRAM_BUCKETS
        ),
    ),
    schedules=(
        create_count_all_playlists_schedule,
        create_enforce_max_replay_retention_schedule,
        create_replay_count_metrics_schedule,
    ),
)
