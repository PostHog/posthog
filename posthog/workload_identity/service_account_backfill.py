"""Gives each trust policy without a service account its own one, so its tokens stop acting as the organization owner."""

from collections.abc import Callable, Mapping, Sequence
from typing import cast

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.models import OrganizationMembership
from posthog.models.workload_trust_policy import WorkloadTrustPolicy, workload_provider_choices
from posthog.scopes.catalog import APIScopeObject, translate_renamed_scopes
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade.api import (
    access_rules,
    bulk_set_object_access_controls,
    every_member_has_resource_access,
    object_ids_restricted_from_any_member,
    set_resource_access_rule,
)
from products.access_control.backend.facade.contracts import SetObjectAccessControlInput
from products.access_control.backend.facade.user_access_control import ACCESS_CONTROL_RESOURCES, AccessControlLevel

SERVICE_ACCOUNT_NAME_MAX_LENGTH = 150


@frozen
class PolicyServiceAccountBackfillResult:
    linked: tuple[str, ...]
    granted_access: tuple[str, ...]
    failed: Mapping[str, str]


def service_account_name_for_policy(policy: WorkloadTrustPolicy) -> str:
    provider_name = workload_provider_choices().get(policy.provider, policy.provider)
    suffix = f" ({provider_name})"
    return policy.name[: SERVICE_ACCOUNT_NAME_MAX_LENGTH - len(suffix)] + suffix


def _project_is_private(team_id: int) -> bool:
    return any(
        rule.resource_id == str(team_id)
        and rule.organization_member_id is None
        and rule.role_id is None
        and rule.access_level == "none"
        for rule in access_rules(team_id=team_id, resources=["project"])
    )


def _scoped_resource_levels(scopes: Sequence[str]) -> dict[APIScopeObject, AccessControlLevel]:
    """The access level each scoped resource needs: editor for a write scope, viewer for a read scope."""
    levels: dict[APIScopeObject, AccessControlLevel] = {}
    for scope in translate_renamed_scopes(scopes):
        resource, _, action = scope.partition(":")
        if resource not in ACCESS_CONTROL_RESOURCES:
            continue
        resource_object = cast(APIScopeObject, resource)
        if action == "write" or levels.get(resource_object) != "editor":
            levels[resource_object] = "editor" if action == "write" else "viewer"
    return levels


def _grant_scoped_resource_access(team_id: int, membership: OrganizationMembership, scopes: Sequence[str]) -> bool:
    """Gives the account a member rule wherever a rule restricts a scoped resource, or one of its objects, below
    what the scope needs. The owner the policy acted as bypassed those rules, so without these the policy's
    tokens would lose access they had."""
    granted = False
    for resource, level in _scoped_resource_levels(scopes).items():
        if not every_member_has_resource_access(team_id=team_id, resource=resource, required_level=level):
            set_resource_access_rule(
                team_id=team_id, resource=resource, access_level=level, organization_member_id=membership.id
            )
            granted = True
        restricted = object_ids_restricted_from_any_member(team_id=team_id, resource=resource, required_level=level)
        bulk_set_object_access_controls(
            team_id=team_id,
            inputs=[
                SetObjectAccessControlInput(
                    resource=resource, resource_id=resource_id, access_level=level, organization_member_id=membership.id
                )
                for resource_id in sorted(restricted)
            ],
        )
        granted = granted or bool(restricted)
    return granted


def _link_policy(policy_id: str) -> tuple[bool, bool]:
    """Returns whether the policy was linked, and whether it needed explicit access rules."""
    with transaction.atomic():
        policy = (
            WorkloadTrustPolicy.objects.unscoped()
            .select_for_update(of=("self",))
            .select_related("team__organization")
            .get(pk=policy_id)
        )
        # Another run, or an admin in the settings page, may have set one since the policy was listed.
        if policy.service_account_id is not None:
            return False, False

        membership = create_service_account(policy.team.organization, name=service_account_name_for_policy(policy))
        # The organization owner a token acted as before could read a private project. A service account
        # is a plain member, so without this rule the policy's tokens would lose that project.
        granted = _project_is_private(policy.team_id)
        if granted:
            bulk_set_object_access_controls(
                team_id=policy.team_id,
                inputs=[
                    SetObjectAccessControlInput(
                        resource="project",
                        resource_id=str(policy.team_id),
                        access_level="member",
                        organization_member_id=membership.id,
                    )
                ],
            )

        granted = _grant_scoped_resource_access(policy.team_id, membership, policy.scopes) or granted

        policy.service_account = membership.user
        policy.save(update_fields=["service_account", "updated_at"])
        return True, granted


def backfill_policy_service_accounts(
    *, dry_run: bool, team_ids: Sequence[int] | None = None, log: Callable[[str], None] = print
) -> PolicyServiceAccountBackfillResult:
    policies = WorkloadTrustPolicy.objects.unscoped().filter(service_account__isnull=True).order_by("created_at")
    if team_ids:
        policies = policies.filter(team_id__in=team_ids)

    linked: list[str] = []
    granted_access: list[str] = []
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
            granted_access.append(policy_id)
    return PolicyServiceAccountBackfillResult(linked=tuple(linked), granted_access=tuple(granted_access), failed=failed)
