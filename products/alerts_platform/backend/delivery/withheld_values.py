"""Leaves the checks' values out of a delivery when the alert's source says they must not go out."""

from __future__ import annotations

from dataclasses import replace

import structlog

from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    EvaluationAnnouncement,
    SourceKind,
    SourceValueWithholder,
)

logger = structlog.get_logger(__name__)

_withholders: dict[SourceKind, SourceValueWithholder] = {}


def register(source: SourceKind, withholder: SourceValueWithholder) -> None:
    registered = _withholders.get(source)
    if registered is not None and registered is not withholder:
        raise RuntimeError(f"A different value withholder is already registered for {source} alerts.")
    _withholders[source] = withholder


def without_withheld_values(
    request: AlertDeliveryRequest, announcement: EvaluationAnnouncement
) -> EvaluationAnnouncement:
    withholder = _withholders.get(request.source)
    if withholder is None or all(transition.value is None for transition in announcement.transitions):
        return announcement
    try:
        withheld = withholder(
            team_id=request.team_id,
            source_configs=[transition.source_config for transition in announcement.transitions],
        )
    except Exception:
        logger.exception("alerts_platform_value_withholder_failed", configuration_id=request.configuration_id)
        withheld = True
    if not withheld:
        return announcement
    return replace(
        announcement, transitions=tuple(replace(transition, value=None) for transition in announcement.transitions)
    )
