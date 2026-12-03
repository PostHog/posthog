from collections.abc import Callable

from products.session_replay.backend.temporal.export_recordings.activities import (
    check_destination,
    export_shard,
    load_day_viewports,
    wait_for_export_pool,
    write_summary,
)
from products.session_replay.backend.temporal.export_recordings.workflow import ExportRecordingsWorkflow

EXPORT_RECORDINGS_WORKFLOWS = [ExportRecordingsWorkflow]

EXPORT_RECORDINGS_ACTIVITIES: list[Callable[..., object]] = [
    check_destination,
    wait_for_export_pool,
    load_day_viewports,
    export_shard,
    write_summary,
]
