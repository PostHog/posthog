"""Gives each trust policy without a service account its own one, so its tokens stop acting as the organization owner."""

from collections.abc import Callable, Mapping, Sequence

from django.db import transaction

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.workload_trust_policy import WorkloadTrustPolicy, workload_provider_choices
from posthog.service_accounts.operations import create_service_account

SERVICE_ACCOUNT_NAME_MAX_LENGTH = 150


@frozen
class PolicyServiceAccountBackfillResult:
    linked: tuple[str, ...]
    # Policies in an organization with access control, where the account gets the access rules that apply to
    # every member and the owner it replaces bypassed them, so a person checks its access by hand.
    needs_review: tuple[str, ...]
    failed: Mapping[str, str]


def service_account_name_for_policy(policy: WorkloadTrustPolicy) -> str:
    provider_name = workload_provider_choices().get(policy.provider, policy.provider)
    suffix = f" ({provider_name})"
    return policy.name[: SERVICE_ACCOUNT_NAME_MAX_LENGTH - len(suffix)] + suffix


def _owner_could_use_tokens(organization: Organization) -> bool:
    """Whether the organization owner the policy's tokens acted as could use them: the exchange
    found an active owner, and verified domain enforcement admitted that owner."""
    owner = (
        OrganizationMembership.objects.filter(
            organization_id=organization.id, level=OrganizationMembership.Level.OWNER, user__is_active=True
        )
        .select_related("user")
        .order_by("joined_at", "id")
        .first()
    )
    return owner is not None and not OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(
        owner.user, organization
    )


def _link_policy(team_id: int, policy_id: str) -> bool:
    """Returns whether this run linked the policy."""
    with transaction.atomic():
        policy = (
            WorkloadTrustPolicy.objects.unscoped()
            .select_for_update(of=("self",))
            .select_related("team__organization")
            .get(pk=policy_id, team_id=team_id)
        )
        # Another run, or an admin in the settings page, may have set one since the policy was listed.
        if policy.service_account_id is not None:
            return False

        membership = create_service_account(policy.team.organization, name=service_account_name_for_policy(policy))
        policy.service_account = membership.user
        # A service account is exempt from the checks that stopped the owner. For a policy whose tokens the
        # owner could not use, the account starts disabled, so the policy still matches and the exchange
        # still refuses, rather than a broader policy matching instead. A disabled policy gets a disabled
        # account too, so an API key for the account cannot be used before an admin reviews it.
        if not policy.enabled or not _owner_could_use_tokens(policy.team.organization):
            membership.user.is_active = False
            membership.user.save(update_fields=["is_active"])
        policy.save(update_fields=["service_account", "updated_at"])
        return True


def backfill_policy_service_accounts(
    *, dry_run: bool, team_ids: Sequence[int] | None = None, log: Callable[[str], None] = print
) -> PolicyServiceAccountBackfillResult:
    policies = WorkloadTrustPolicy.objects.unscoped().filter(service_account__isnull=True).order_by("created_at")
    if team_ids:
        policies = policies.filter(team_id__in=team_ids)

    linked: list[str] = []
    needs_review: list[str] = []
    failed: dict[str, str] = {}
    for policy in policies.select_related("team__organization"):
        policy_id = str(policy.id)
        name = service_account_name_for_policy(policy)
        review = policy.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL)
        note = " Its organization has access control, so check the account's access." if review else ""
        if dry_run:
            log(f"Would create service account {name!r} for policy {policy_id} in team {policy.team_id}.{note}")
            linked.append(policy_id)
        else:
            try:
                was_linked = _link_policy(policy.team_id, policy_id)
            except Exception as error:
                # One broken policy must not stop the rest. The caller fails the run after the loop.
                failed[policy_id] = f"{type(error).__name__}: {error}"
                log(f"Failed to link policy {policy_id}: {failed[policy_id]}")
                continue
            if not was_linked:
                continue
            linked.append(policy_id)
            log(f"Created service account {name!r} for policy {policy_id} in team {policy.team_id}.{note}")
        if review:
            needs_review.append(policy_id)
    return PolicyServiceAccountBackfillResult(linked=tuple(linked), needs_review=tuple(needs_review), failed=failed)
