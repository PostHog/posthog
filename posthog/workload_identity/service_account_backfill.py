"""Gives each trust policy without a service account its own one, so its tokens stop acting as the organization owner."""

from collections.abc import Callable, Mapping, Sequence

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.models.workload_trust_policy import WorkloadTrustPolicy, workload_provider_choices
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.models.access_control import AccessControl

SERVICE_ACCOUNT_NAME_MAX_LENGTH = 150


@frozen
class PolicyServiceAccountBackfillResult:
    linked: tuple[str, ...]
    granted_project_access: tuple[str, ...]
    failed: Mapping[str, str]


def service_account_name_for_policy(policy: WorkloadTrustPolicy) -> str:
    provider_name = workload_provider_choices().get(policy.provider, policy.provider)
    suffix = f" ({provider_name})"
    return policy.name[: SERVICE_ACCOUNT_NAME_MAX_LENGTH - len(suffix)] + suffix


def _project_is_private(team_id: int) -> bool:
    return AccessControl.objects.filter(
        team_id=team_id,
        resource="project",
        resource_id=str(team_id),
        organization_member__isnull=True,
        role__isnull=True,
        access_level="none",
    ).exists()


def _link_policy(policy_id: str) -> tuple[bool, bool]:
    """Returns whether the policy was linked, and whether its project needed an explicit access rule."""
    with transaction.atomic():
        policy = (
            WorkloadTrustPolicy.objects.unscoped()
            .select_for_update()
            .select_related("team__organization")
            .get(pk=policy_id)
        )
        # Another run, or an admin in the settings page, may have set one since the policy was listed.
        if policy.service_account_id is not None:
            return False, False

        membership = create_service_account(policy.team.organization, name=service_account_name_for_policy(policy))
        # The organization owner a token acted as before could read a private project. A service account
        # is a plain member, so without this rule the policy's tokens would lose that project.
        private = _project_is_private(policy.team_id)
        if private:
            AccessControl.objects.create(
                team_id=policy.team_id,
                resource="project",
                resource_id=str(policy.team_id),
                organization_member=membership,
                access_level="member",
            )

        policy.service_account = membership.user
        policy.save(update_fields=["service_account", "updated_at"])
        return True, private


def backfill_policy_service_accounts(
    *, dry_run: bool, team_ids: Sequence[int] | None = None, log: Callable[[str], None] = print
) -> PolicyServiceAccountBackfillResult:
    policies = WorkloadTrustPolicy.objects.unscoped().filter(service_account__isnull=True).order_by("created_at")
    if team_ids:
        policies = policies.filter(team_id__in=team_ids)

    linked: list[str] = []
    granted_project_access: list[str] = []
    failed: dict[str, str] = {}
    for policy in policies.only("id", "team_id", "name", "provider"):
        policy_id = str(policy.id)
        name = service_account_name_for_policy(policy)
        if dry_run:
            log(f"Would create service account {name!r} for policy {policy_id} in team {policy.team_id}")
            linked.append(policy_id)
            continue
        try:
            was_linked, granted = _link_policy(policy_id)
        except Exception as error:
            # One broken policy must not stop the rest. The caller fails the run after the loop.
            failed[policy_id] = f"{type(error).__name__}: {error}"
            log(f"Failed to link policy {policy_id}: {failed[policy_id]}")
            continue
        if was_linked:
            linked.append(policy_id)
            log(f"Created service account {name!r} for policy {policy_id} in team {policy.team_id}")
        if granted:
            granted_project_access.append(policy_id)
    return PolicyServiceAccountBackfillResult(
        linked=tuple(linked), granted_project_access=tuple(granted_project_access), failed=failed
    )
