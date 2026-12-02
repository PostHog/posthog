from temporalio import activity

from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.sweep_types import AdvanceScannerWatermarkInputs


@activity.defn
@track_activity()
def advance_scanner_watermark_activity(inputs: AdvanceScannerWatermarkInputs) -> None:
    advance_scanner_watermark(inputs)


def advance_scanner_watermark(inputs: AdvanceScannerWatermarkInputs) -> None:
    updates: dict[str, object] = {
        "last_swept_at": inputs.new_last_swept_at,
        "last_seen_session_id": inputs.new_last_seen_session_id,
    }
    if inputs.new_last_deep_swept_at is not None:
        updates["deep_swept_through"] = inputs.new_last_deep_swept_at
        updates["deep_seen_session_id"] = inputs.new_last_deep_seen_session_id
    scanner = ReplayScanner.objects.filter(pk=inputs.scanner_id)
    if inputs.expected_last_swept_at is not None:
        scanner = scanner.filter(
            last_swept_at=inputs.expected_last_swept_at,
            last_seen_session_id=inputs.expected_last_seen_session_id,
        )
    updated = scanner.update(**updates)
    if updated == 0:
        activity.logger.info(
            "advance_scanner_watermark: scanner gone or watermark moved since the tick",
            extra={"scanner_id": str(inputs.scanner_id)},
        )
