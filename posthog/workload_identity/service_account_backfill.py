"""Gives each trust policy without a service account its own one, so its tokens stop acting as the organization owner."""

from collections.abc import Callable, Mapping, Sequence
from typing import cast

from django.db import transaction

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.workload_trust_policy import (
    WorkloadTrustPolicy,
    workload_provider_choices,
    workload_trust_policy_grantable_scopes,
)
from posthog.scopes.catalog import APIScopeObject, translate_renamed_scopes
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade.api import (
    access_rules,
    bulk_set_object_access_controls,
    get_terraform_lock,
    member_without_rules_has_resource_access,
    object_ids_restricted_for_member_without_rules,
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


def _project_is_private(team_id: int, organization: Organization) -> bool:
    # A stored rule applies only while the organization has access control, and a member rule written
    # now would apply as soon as it gets it back.
    if not organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
        return False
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
    # The exchange issues only scopes that are still grantable, so the others need no access.
    grantable = workload_trust_policy_grantable_scopes()
    for scope in translate_renamed_scopes(scopes):
        if scope not in grantable:
            continue
        resource, _, action = scope.partition(":")
        if resource not in ACCESS_CONTROL_RESOURCES:
            continue
        resource_object = cast(APIScopeObject, resource)
        if action == "write" or levels.get(resource_object) != "editor":
            levels[resource_object] = "editor" if action == "write" else "viewer"
    return levels


@frozen
class _AccessGrant:
    resource: str
    resource_id: str | None
    access_level: str


def _grants_needed(team_id: int, organization: Organization, scopes: Sequence[str]) -> list[_AccessGrant]:
    """The member rules the account needs to keep what the owner the policy acted as could reach. The owner
    bypassed the access rules of the project. The new account has no roles and no rules of its own, so it
    needs a rule wherever the rules for everyone leave the project, a scoped resource, or one of its objects
    below what the policy uses."""
    grants: list[_AccessGrant] = []
    if _project_is_private(team_id, organization):
        grants.append(_AccessGrant(resource="project", resource_id=str(team_id), access_level="member"))
    for resource, level in _scoped_resource_levels(scopes).items():
        if not member_without_rules_has_resource_access(team_id=team_id, resource=resource, required_level=level):
            grants.append(_AccessGrant(resource=resource, resource_id=None, access_level=level))
        restricted = object_ids_restricted_for_member_without_rules(
            team_id=team_id, resource=resource, required_level=level
        )
        grants.extend(
            _AccessGrant(resource=resource, resource_id=resource_id, access_level=level)
            for resource_id in sorted(restricted)
        )
    return grants


def _apply_grants(team_id: int, membership: OrganizationMembership, grants: Sequence[_AccessGrant]) -> None:
    for grant in grants:
        if grant.resource_id is None:
            set_resource_access_rule(
                team_id=team_id,
                resource=grant.resource,
                access_level=grant.access_level,
                organization_member_id=membership.id,
            )
    bulk_set_object_access_controls(
        team_id=team_id,
        inputs=[
            SetObjectAccessControlInput(
                resource=grant.resource,
                resource_id=grant.resource_id,
                access_level=grant.access_level,
                organization_member_id=membership.id,
            )
            for grant in grants
            if grant.resource_id is not None
        ],
    )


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


class TerraformManagedProject(Exception):
    pass


@frozen
class _LinkOutcome:
    linked: bool
    granted_access: bool


def _link_policy(team_id: int, policy_id: str) -> _LinkOutcome:
    with transaction.atomic():
        policy = (
            WorkloadTrustPolicy.objects.unscoped()
            .select_for_update(of=("self",))
            .select_related("team__organization")
            .get(pk=policy_id, team_id=team_id)
        )
        # Another run, or an admin in the settings page, may have set one since the policy was listed.
        if policy.service_account_id is not None:
            return _LinkOutcome(linked=False, granted_access=False)

        grants = _grants_needed(policy.team_id, policy.team.organization, policy.scopes)
        # Only the Terraform account may write rules on a project Terraform manages, so those rules go in
        # through Terraform and the policy waits for them.
        if grants and get_terraform_lock(team_id=policy.team_id).managed:
            raise TerraformManagedProject(
                "Terraform manages the project's access rules. Add the account's rules there, then rerun."
            )

        membership = create_service_account(policy.team.organization, name=service_account_name_for_policy(policy))
        _apply_grants(policy.team_id, membership, grants)

        policy.service_account = membership.user
        update_fields = ["service_account", "updated_at"]
        # A service account is exempt from the checks that stopped the owner. For a policy whose tokens the
        # owner could not use, the account starts disabled, so the policy still matches and the exchange
        # still refuses, rather than a broader policy matching instead. A disabled policy gets a disabled
        # account too, so an API key for the account cannot use the grants before an admin reviews it.
        if not policy.enabled or not _owner_could_use_tokens(policy.team.organization):
            membership.user.is_active = False
            membership.user.save(update_fields=["is_active"])
        policy.save(update_fields=update_fields)
        return _LinkOutcome(linked=True, granted_access=bool(grants))


def backfill_policy_service_accounts(
    *, dry_run: bool, team_ids: Sequence[int] | None = None, log: Callable[[str], None] = print
) -> PolicyServiceAccountBackfillResult:
    policies = WorkloadTrustPolicy.objects.unscoped().filter(service_account__isnull=True).order_by("created_at")
    if team_ids:
        policies = policies.filter(team_id__in=team_ids)

    linked: list[str] = []
    granted_access: list[str] = []
    failed: dict[str, str] = {}
    for policy in policies.select_related("team__organization"):
        policy_id = str(policy.id)
        name = service_account_name_for_policy(policy)
        if dry_run:
            log(f"Would create service account {name!r} for policy {policy_id} in team {policy.team_id}")
            grants = _grants_needed(policy.team_id, policy.team.organization, policy.scopes)
            for grant in grants:
                target = grant.resource if grant.resource_id is None else f"{grant.resource} {grant.resource_id}"
                log(f"  and give it {grant.access_level} access to {target}")
            linked.append(policy_id)
            if grants:
                granted_access.append(policy_id)
            continue
        try:
            outcome = _link_policy(policy.team_id, policy_id)
        except Exception as error:
            # One broken policy must not stop the rest. The caller fails the run after the loop.
            failed[policy_id] = f"{type(error).__name__}: {error}"
            log(f"Failed to link policy {policy_id}: {failed[policy_id]}")
            continue
        if outcome.linked:
            linked.append(policy_id)
            log(f"Created service account {name!r} for policy {policy_id} in team {policy.team_id}")
        if outcome.granted_access:
            granted_access.append(policy_id)
    return PolicyServiceAccountBackfillResult(linked=tuple(linked), granted_access=tuple(granted_access), failed=failed)
