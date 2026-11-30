"""Send the weekly proposed metrics runs to PostHog's own project as events, so that staff can watch the flow.

The capture is best effort. A failed capture logs a warning and does not fail the run, so in rare cases an
event is lost.
"""

from typing import Any, Literal

import structlog

from posthog.dataclasses import frozen
from posthog.ph_client import ph_background_capture
from posthog.utils import get_instance_region

logger = structlog.get_logger(__name__)

RUN_FINISHED_EVENT = "data catalog proposed metrics run finished"

RunStart = Literal["schedule", "manual"]


@frozen
class ProposedMetricsRunTotals:
    """The totals of one workflow run. ``teams_eligible`` counts the requested teams that are on the compute list."""

    started_by: RunStart
    teams_requested: int
    teams_eligible: int
    teams_suggested: int
    teams_skipped: int
    teams_failed: int
    draft_failures: int
    failed_error_types: dict[str, int]
    duration_seconds: float


def capture_run_finished(totals: ProposedMetricsRunTotals) -> None:
    _capture(
        RUN_FINISHED_EVENT,
        distinct_id="data_catalog_proposed_metrics",
        properties={
            "started_by": totals.started_by,
            "teams_requested": totals.teams_requested,
            "teams_eligible": totals.teams_eligible,
            "teams_suggested": totals.teams_suggested,
            "teams_skipped": totals.teams_skipped,
            "teams_failed": totals.teams_failed,
            "draft_failures": totals.draft_failures,
            "failed_error_types": totals.failed_error_types,
            "duration_seconds": totals.duration_seconds,
        },
    )


def _capture(event: str, *, distinct_id: str, properties: dict[str, Any]) -> None:
    try:
        # The US and the EU runs send to one project. The region tells their events apart.
        ph_background_capture(event_region=get_instance_region())(
            distinct_id=distinct_id,
            event=event,
            properties={"$process_person_profile": False, **properties},
        )
    except Exception as error:
        # A raise would fail the run after its teams ran.
        logger.warning(
            "data_catalog_proposed_metrics_capture_failed", event_name=event, error_type=type(error).__name__
        )
