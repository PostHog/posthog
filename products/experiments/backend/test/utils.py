from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any, Literal

from unittest.mock import patch

from django.test import override_settings

from posthog.models.instance_setting import override_instance_config

from products.experiments.backend.recalculation.kill_switch import (
    RECALCULATION_ENABLED_SETTING,
    RECALCULATION_PAUSED_FEATURE_FLAG,
)

# Tests run as a self-hosted deployment with no cutoff, so a test sets one with override_exposure_event_cutoff.
EXPERIMENT_EXPOSURE_EVENT_CUTOFF = datetime(2026, 9, 1, tzinfo=UTC)


def override_exposure_event_cutoff(*, enabled: bool) -> override_settings:
    """Sets settings.EXPERIMENT_EXPOSURE_EVENT_CUTOFF as PostHog Cloud does, or unsets it as other deployments do."""
    return override_settings(EXPERIMENT_EXPOSURE_EVENT_CUTOFF=EXPERIMENT_EXPOSURE_EVENT_CUTOFF if enabled else None)


def patch_calculation_key_version(key_version: int) -> AbstractContextManager[Any]:
    """Makes every new operation use this calculation key version, as the activation decision would."""
    return patch(
        "products.experiments.backend.metric_calculation.config.resolve_calculation_key_version",
        return_value=key_version,
    )


def pause_team_recalculations(team_id: int) -> AbstractContextManager[Any]:
    """Turns the recalculation pause flag on for this team only, as a condition on the project id would."""

    def flag_enabled(key: str, _distinct_id: str, **kwargs: Any) -> bool:
        return key == RECALCULATION_PAUSED_FEATURE_FLAG and kwargs["group_properties"]["project"]["id"] == str(team_id)

    return patch(
        "products.experiments.backend.recalculation.kill_switch.feature_enabled_or_false", side_effect=flag_enabled
    )


def pause_recalculations(paused_for: Literal["instance", "team"], team_id: int) -> AbstractContextManager[Any]:
    """Pauses recalculations for every team with the instance setting, or for this team only with the flag."""
    if paused_for == "instance":
        return override_instance_config(RECALCULATION_ENABLED_SETTING, False)
    return pause_team_recalculations(team_id)
