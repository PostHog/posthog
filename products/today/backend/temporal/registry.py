from typing import TYPE_CHECKING

from products.today.backend.temporal.activities import (
    detect_wrapped_products_activity,
    fail_wrapped_activity,
    fetch_wrapped_stats_activity,
    finalize_highlights_activity,
    finalize_wrapped_activity,
    resolve_pins_activity,
    run_highlight_source_activity,
    voice_wrapped_narration_activity,
    write_wrapped_narration_activity,
)
from products.today.backend.temporal.workflows import ComputeTodayHighlightsWorkflow, ComputeTodayWrappedWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [ComputeTodayHighlightsWorkflow, ComputeTodayWrappedWorkflow]
ACTIVITIES: list[ActivityDefinition] = [
    run_highlight_source_activity,
    resolve_pins_activity,
    finalize_highlights_activity,
    detect_wrapped_products_activity,
    fetch_wrapped_stats_activity,
    write_wrapped_narration_activity,
    voice_wrapped_narration_activity,
    finalize_wrapped_activity,
    fail_wrapped_activity,
]
