"""Decide which teams get the weekly proposed metrics run.

Two gates hold the flow. The compute gate decides who gets a run, and the UI flag decides who sees the
list. Only the compute gate is here, so a team can get proposals before anyone sees them.
"""

from collections.abc import Iterable
from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics

from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.models import Organization, Team

from products.legal_documents.backend.facade.api import SIGNED_BAA_ANNOTATION, annotate_signed_baa

from ..facade.enums import PROPOSED_METRICS_COMPUTE_FLAG_KEY

logger = structlog.get_logger(__name__)

# The flag releases to everyone, and its payload holds the list, so this stand-in id always matches.
_LIST_DISTINCT_ID = "data_catalog_proposed_metrics_compute_list"
_PAYLOAD_KEY = "organization_ids"


class ComputeListUnavailable(Exception):
    """The compute list could not be read or is malformed. The run must take no team."""


@frozen
class OrganizationConsent:
    organization_id: UUID
    ai_data_processing_approved: bool
    signed_baa: bool


def may_compute(organization: OrganizationConsent) -> bool:
    """The AI data processing setting is the consent. A BAA covers no AI feature, so a signed BAA stops the run."""
    return organization.ai_data_processing_approved and not organization.signed_baa


def eligible_organization_ids(
    organizations: Iterable[OrganizationConsent], compute_list: frozenset[UUID]
) -> frozenset[UUID]:
    return frozenset(
        organization.organization_id
        for organization in organizations
        if organization.organization_id in compute_list and may_compute(organization)
    )


def parse_compute_list(payload: object) -> frozenset[UUID]:
    """The organization ids in the flag payload. An empty list is valid and stops every run."""
    if not isinstance(payload, dict) or not isinstance(ids := payload.get(_PAYLOAD_KEY), list):
        raise ComputeListUnavailable(f"The payload is not an object with an {_PAYLOAD_KEY} list.")
    try:
        return frozenset(UUID(str(organization_id)) for organization_id in ids)
    except ValueError as error:
        raise ComputeListUnavailable("The payload holds an organization id that is not a UUID.") from error


def compute_list() -> frozenset[UUID]:
    """The organizations on the compute list. Raises ComputeListUnavailable instead of returning a guess.

    Outside Cloud the list is empty, because only Cloud defines the flag. So a self-hosted install gets no run and no
    error.
    """
    if not is_cloud() and not settings.DEBUG:
        return frozenset()
    try:
        flags = posthoganalytics.evaluate_flags(_LIST_DISTINCT_ID, flag_keys=[PROPOSED_METRICS_COMPUTE_FLAG_KEY])
        payload = flags.get_flag_payload(PROPOSED_METRICS_COMPUTE_FLAG_KEY)
    except Exception as error:
        raise ComputeListUnavailable("The compute flag could not be read.") from error
    # A local stack has no flag definitions, so every local organization is on the list there.
    if payload is None and settings.DEBUG:
        return frozenset(Organization.objects.values_list("id", flat=True))
    return parse_compute_list(payload)


def _consents(organization_ids: Iterable[UUID]) -> list[OrganizationConsent]:
    rows = annotate_signed_baa(Organization.objects.filter(id__in=list(organization_ids))).values_list(
        "id", "is_ai_data_processing_approved", SIGNED_BAA_ANNOTATION
    )
    return [
        OrganizationConsent(organization_id=organization_id, ai_data_processing_approved=bool(approved), signed_baa=baa)
        for organization_id, approved, baa in rows
    ]


def teams_due_for_proposed_metrics() -> list[int]:
    """The teams of every eligible organization, in id order. Reads the compute list once.

    A child environment shares its project's suggestions, so only the project's own team is listed.
    """
    eligible = eligible_organization_ids(_consents(listed := compute_list()), listed)
    return list(
        Team.objects.filter(organization_id__in=eligible, parent_team__isnull=True)
        .order_by("id")
        .values_list("id", flat=True)
    )


def team_may_compute(team_id: int) -> bool:
    """The consent check that every run repeats for each team, because the setting can change after the list was read."""
    organization_id = Team.objects.filter(id=team_id).values_list("organization_id", flat=True).first()
    # A team deleted after the list was read gets no run, so its step ends without a retry.
    if organization_id is None:
        return False
    consents = _consents([organization_id])
    return bool(consents) and may_compute(consents[0])
