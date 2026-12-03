"""Decide which teams get the weekly proposed metrics run.

Two gates hold the flow. The compute gate decides who gets a run, and the UI flag decides who sees the
list. Only the compute gate is here, so a team can get proposals before anyone sees them.
"""

import json
from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics

from posthog.cloud_utils import is_cloud
from posthog.models import Organization, Team

from ..facade.enums import PROPOSED_METRICS_COMPUTE_FLAG_KEY

logger = structlog.get_logger(__name__)

_PAYLOAD_KEY = "organization_ids"


class ComputeListUnavailable(Exception):
    """The compute list could not be read or is malformed. The run must take no team."""


def parse_compute_list(payload: object) -> frozenset[UUID]:
    """The organization ids in the flag payload. An empty list is valid and stops every run."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as error:
            raise ComputeListUnavailable("The payload is not JSON.") from error
    if not isinstance(payload, dict) or not isinstance(ids := payload.get(_PAYLOAD_KEY), list):
        raise ComputeListUnavailable(f"The payload is not an object with an {_PAYLOAD_KEY} list.")
    try:
        return frozenset(UUID(str(organization_id)) for organization_id in ids)
    except ValueError as error:
        raise ComputeListUnavailable("The payload holds an organization id that is not a UUID.") from error


def compute_list() -> frozenset[UUID]:
    """The organizations on the compute list. Raises ComputeListUnavailable instead of returning a guess.

    Outside Cloud the list is empty, because only Cloud defines the flag. So a self-hosted install gets no run and no
    error. The flag is a remote config flag with an encrypted payload, so `/flags` does not return the list.
    """
    if not is_cloud() and not settings.DEBUG:
        return frozenset()
    try:
        payload = posthoganalytics.get_remote_config_payload(PROPOSED_METRICS_COMPUTE_FLAG_KEY)
    except Exception as error:
        raise ComputeListUnavailable("The compute flag could not be read.") from error
    # A local stack has no flag definitions, so every local organization is on the list there.
    if payload is None and settings.DEBUG:
        return frozenset(Organization.objects.values_list("id", flat=True))
    return parse_compute_list(payload)


def teams_due_for_proposed_metrics() -> list[int]:
    """The teams of every listed organization that approved AI data processing, in id order.

    A child environment shares its project's suggestions, so only the project's own team is listed.
    """
    return list(
        Team.objects.filter(
            organization_id__in=compute_list(),
            organization__is_ai_data_processing_approved=True,
            parent_team__isnull=True,
        )
        .order_by("id")
        .values_list("id", flat=True)
    )


def team_consents(team_id: int) -> bool:
    """Whether the team's organization approves AI data processing. A deleted team does not."""
    return Team.objects.filter(id=team_id, organization__is_ai_data_processing_approved=True).exists()


def team_may_compute(team_id: int) -> bool:
    """The gate that every run repeats for each team, because the consent and the list can change during a run.

    An unreadable list fails closed, and a team deleted after the list was read gets no run.
    """
    organization_id = (
        Team.objects.filter(id=team_id, organization__is_ai_data_processing_approved=True)
        .values_list("organization_id", flat=True)
        .first()
    )
    if organization_id is None:
        return False
    try:
        return organization_id in compute_list()
    except ComputeListUnavailable:
        logger.warning("data_catalog_proposed_metrics_compute_list_unavailable", team_id=team_id, exc_info=True)
        return False


def project_is_eligible(team_id: int) -> bool:
    """The whole rule for one project team: the compute list and the consent.

    Raises ComputeListUnavailable instead of returning a guess.
    """
    organization_id = Team.objects.values_list("organization_id", flat=True).get(id=team_id)
    return organization_id in compute_list() and team_consents(team_id)
