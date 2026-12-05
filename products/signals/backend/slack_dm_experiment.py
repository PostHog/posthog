"""Experiment enrollment and rollout gate for automatic Slack report direct messages."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics

from posthog.exceptions_capture import capture_exception
from posthog.ph_client import feature_enabled_or_false, ph_scoped_capture

from products.signals.backend.models import SignalReport, SignalTeamConfig

if TYPE_CHECKING:
    from posthog.models.team.team import Team

logger = structlog.get_logger(__name__)

# pinned: feature flag keys and onboarding state key - renaming splits experiment cohorts
SLACK_DM_EXPERIMENT_FLAG = "self-driving-slack-dms"
SLACK_DM_ROLLOUT_FLAG = "self-driving-slack-dms-rollout"
SLACK_DM_VARIANT_KEY = "slack_dm_variant"
SLACK_DM_CONTROL_VARIANT = "control"
SLACK_DM_TEST_VARIANT = "test"
SLACK_DM_VALID_VARIANTS = frozenset({SLACK_DM_CONTROL_VARIANT, SLACK_DM_TEST_VARIANT})


def can_enroll_in_slack_dm_experiment(team: Team, onboarding_origin: str | None) -> bool:
    """Whether completing onboarding on `team` enrolls its organization in the Slack DM experiment.

    Only in-app onboarding counts, and only when no other project in the organization has already
    finished onboarding or has any report.
    """
    if onboarding_origin != "app":
        return False
    other_project_completed = (
        SignalTeamConfig.objects.filter(
            team__organization_id=team.organization_id,
            onboarding__completed_at__isnull=False,
        )
        .exclude(team_id=team.id)
        .exclude(onboarding__completed_at=None)
        .exists()
    )
    if other_project_completed:
        return False
    if SignalReport.objects.filter(team__organization_id=team.organization_id).exists():
        return False
    return True


def resolve_slack_dm_experiment_variant(team: Team, *, onboarding_origin: str | None) -> str | None:
    """Evaluate `self-driving-slack-dms` by organization when eligible for enrollment."""
    if not can_enroll_in_slack_dm_experiment(team, onboarding_origin):
        return None
    org_id = str(team.organization_id)
    try:
        variant = posthoganalytics.get_feature_flag(
            SLACK_DM_EXPERIMENT_FLAG,
            org_id,
            groups={"organization": org_id},
            group_properties={"organization": {"id": org_id}},
            send_feature_flag_events=False,
        )
    except Exception as error:
        capture_exception(error)
        return None
    return variant if isinstance(variant, str) and variant in SLACK_DM_VALID_VARIANTS else None


def capture_slack_dm_exposure(team: Team, variant: str) -> None:
    """Capture `$experiment_exposure` with the organization as both distinct id and group."""
    if variant not in SLACK_DM_VALID_VARIANTS:
        return
    org_id = str(team.organization_id)
    try:
        with ph_scoped_capture() as capture:
            capture(
                distinct_id=org_id,
                event="$experiment_exposure",
                groups={"organization": org_id},
                properties={
                    "$feature_flag": SLACK_DM_EXPERIMENT_FLAG,
                    "$feature_flag_response": variant,
                    f"$feature/{SLACK_DM_EXPERIMENT_FLAG}": variant,
                },
            )
    except Exception as error:
        capture_exception(error)


def organization_slack_dm_variant(organization_id: UUID) -> str | None:
    """Return the stored experiment variant for any project in the organization, earliest first."""
    onboardings = (
        SignalTeamConfig.objects.filter(
            team__organization_id=organization_id,
            onboarding__has_key=SLACK_DM_VARIANT_KEY,
        )
        .order_by("created_at")
        .values_list("onboarding", flat=True)
    )
    for onboarding in onboardings:
        variant = onboarding.get(SLACK_DM_VARIANT_KEY) if isinstance(onboarding, dict) else None
        if isinstance(variant, str) and variant in SLACK_DM_VALID_VARIANTS:
            return variant
    return None


def automatic_direct_messages_enabled(team: Team) -> bool:
    """Whether automatic Slack report DMs are on for `team`'s organization.

    A stored experiment variant on any project of the organization wins (test on, control off).
    Without one, the local boolean rollout flag decides, failing closed and staying off in DEBUG.
    """
    variant = organization_slack_dm_variant(team.organization_id)
    if variant == SLACK_DM_TEST_VARIANT:
        return True
    if variant == SLACK_DM_CONTROL_VARIANT:
        return False
    if settings.DEBUG:
        return False
    org_id = str(team.organization_id)
    try:
        return feature_enabled_or_false(
            SLACK_DM_ROLLOUT_FLAG,
            org_id,
            groups={"organization": org_id},
            group_properties={"organization": {"id": org_id}},
            send_feature_flag_events=False,
            only_evaluate_locally=True,
        )
    except Exception:
        logger.warning(
            "signals_slack_dm_rollout_flag_failed",
            organization_id=org_id,
            exc_info=True,
        )
        return False
