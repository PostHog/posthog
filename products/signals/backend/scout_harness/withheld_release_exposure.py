"""Experiment exposures for the percentage release of a fleet-withheld scout.

The coordinator resolves each project's arm on every tick (`team_limits.withheld_release_arms`) and
hands the eligible ones here. One `$experiment_exposure` goes out per project, flag key and variant.
A cache marker stops the next tick from sending it again. A lost marker only repeats an exposure,
which the Experiments product reads as the same first exposure, so the marker does not need to be
durable.
"""

from __future__ import annotations

from collections.abc import Sequence

from django.core.cache import cache

import structlog

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.ph_client import ph_background_capture
from posthog.utils import get_instance_region

from products.signals.backend.scout_harness.team_limits import WithheldReleaseArm

logger = structlog.get_logger(__name__)

EXPOSURE_EVENT = "$experiment_exposure"
EXPOSURE_MARKER_TTL_SECONDS = 90 * 24 * 60 * 60


@frozen
class WithheldReleaseExposure:
    team: Team
    arm: WithheldReleaseArm


def exposure_marker_key(team_id: int, arm: WithheldReleaseArm) -> str:
    # The variant is in the key, so a project that a wider percent moves from control to test sends
    # a second exposure. The Experiments product then handles it as a project seen in two variants,
    # and `rollout_percent` on both events shows when the move happened.
    return f"signals_scout:withheld_release_exposure:{arm.flag_key}:{arm.variant}:{team_id}"


def capture_withheld_release_exposures(exposures: Sequence[WithheldReleaseExposure]) -> int:
    """Send the exposures not already marked as sent, and return how many were sent.

    A cache or capture failure is logged and never raised, because exposure telemetry must not
    fail the coordinator tick.
    """
    if not exposures:
        return 0
    by_key = {exposure_marker_key(exposure.team.id, exposure.arm): exposure for exposure in exposures}
    try:
        already_sent = cache.get_many(list(by_key))
    except Exception as error:
        capture_exception(error)
        return 0
    region = get_instance_region()
    capture = ph_background_capture(event_region=region)
    sent: dict[str, bool] = {}
    for key, exposure in by_key.items():
        if key in already_sent:
            continue
        team, arm = exposure.team, exposure.arm
        try:
            capture(
                distinct_id=str(team.uuid),
                event=EXPOSURE_EVENT,
                groups=groups(team.organization, team),
                properties={
                    "$feature_flag": arm.flag_key,
                    "$feature_flag_response": arm.variant,
                    f"$feature/{arm.flag_key}": arm.variant,
                    "skill_name": arm.skill_name,
                    "rollout_bucket": arm.bucket,
                    "rollout_percent": arm.percent,
                    "region": region,
                },
            )
        except Exception as error:
            capture_exception(error)
            continue
        sent[key] = True
    if sent:
        try:
            cache.set_many(sent, timeout=EXPOSURE_MARKER_TTL_SECONDS)
        except Exception as error:
            capture_exception(error)
    logger.info("signals_scout coordinator: withheld release exposures", sent=len(sent), candidates=len(by_key))
    return len(sent)
