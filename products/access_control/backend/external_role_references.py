from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models.signals import post_save
from django.utils import timezone

from posthog.models import OrganizationMembership, User

from products.access_control.backend.facade import contracts
from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.role_external_reference import RoleExternalReference


class ExternalRoleReferenceNotFoundError(LookupError):
    """The external role reference does not exist in this organization."""


class ExternalRoleSyncConflictError(ValueError):
    def __init__(self, message: str = "This team mapping changed. Refresh it before syncing.") -> None:
        super().__init__(message)


def external_role_reference_conflict_field(error: IntegrityError) -> str | None:
    constraint = getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
    return {
        "unique_role_ext_ref_slug_per_org": "slug",
        "unique_role_ext_ref_id_per_org": "ID",
    }.get(constraint or "")


def lock_external_role_reference_for_edit(*, organization_id: UUID, reference_id: UUID, updated_at: datetime) -> None:
    """Hold the validated revision until the caller's edit transaction commits."""
    if (
        not RoleExternalReference.objects.select_for_update()
        .filter(organization_id=organization_id, id=reference_id, updated_at=updated_at)
        .exists()
    ):
        raise ExternalRoleSyncConflictError()


def valid_role_member_user_ids_by_role(*, role_ids: Collection[UUID]) -> dict[UUID, frozenset[int]]:
    members_by_role: dict[UUID, set[int]] = defaultdict(set)
    rows = (
        RoleMembership.objects.filter(role_id__in=role_ids).valid_for_authorization().values_list("role_id", "user_id")
    )
    for role_id, user_id in rows:
        members_by_role[role_id].add(user_id)
    return {role_id: frozenset(members_by_role[role_id]) for role_id in role_ids}


def _to_external_role_reference_dto(row: RoleExternalReference) -> contracts.ExternalRoleReference:
    return contracts.ExternalRoleReference(
        id=row.id,
        provider=row.provider,
        provider_organization_id=row.provider_organization_id,
        provider_role_id=row.provider_role_id,
        provider_role_slug=row.provider_role_slug,
        provider_role_name=row.provider_role_name,
        role_id=row.role_id,
        role_name=row.role.name,
        updated_at=row.updated_at,
        sync_mode=contracts.RoleSyncMode(row.sync_mode),
        match_reason=row.match_reason,
        orphaned_at=row.orphaned_at,
        last_synced_at=row.last_synced_at,
    )


def list_organization_roles(*, organization_id: UUID | str) -> list[contracts.OrganizationRole]:
    role_rows = list(
        Role.objects.filter(organization_id=organization_id).order_by("name", "id").values_list("id", "name")
    )
    members_by_role = valid_role_member_user_ids_by_role(role_ids=[role_id for role_id, _ in role_rows])
    return [
        contracts.OrganizationRole(
            id=role_id,
            name=role_name,
            member_user_ids=members_by_role[role_id],
        )
        for role_id, role_name in role_rows
    ]


def list_external_role_references(
    *,
    organization_id: UUID | str,
    provider: str | None = "github",
) -> list[contracts.ExternalRoleReference]:
    qs = RoleExternalReference.objects.filter(organization_id=organization_id).select_related("role")
    if provider is not None:
        qs = qs.filter(provider=provider)
    return [
        _to_external_role_reference_dto(row)
        for row in qs.order_by("provider", "provider_organization_id", "provider_role_slug", "id")
    ]


def get_external_role_reference(
    *,
    organization_id: UUID | str,
    reference_id: UUID | str,
) -> contracts.ExternalRoleReference:
    row = (
        RoleExternalReference.objects.filter(organization_id=organization_id, id=reference_id)
        .select_related("role")
        .first()
    )
    if row is None:
        raise ExternalRoleReferenceNotFoundError(str(reference_id))
    return _to_external_role_reference_dto(row)


def _clear_orphaned_slug(
    *,
    organization_id: UUID | str,
    provider: str,
    provider_organization_id: str,
    slug: str | None,
    provider_role_id: str,
) -> None:
    if slug:
        RoleExternalReference.objects.filter(
            organization_id=organization_id,
            provider=provider,
            provider_organization_id__iexact=provider_organization_id,
            provider_role_slug__iexact=slug,
            orphaned_at__isnull=False,
        ).exclude(provider_role_id__iexact=provider_role_id).update(provider_role_slug=None, updated_at=timezone.now())


def propose_external_role_reference(
    *,
    organization_id: UUID | str,
    role_id: UUID,
    provider: str,
    provider_organization_id: str,
    provider_role_id: str,
    provider_role_slug: str | None,
    provider_role_name: str,
    match_reason: str | None,
    synced_at: datetime,
) -> bool:
    try:
        with transaction.atomic():
            if not Role.objects.select_for_update().filter(organization_id=organization_id, id=role_id).exists():
                return False
            _clear_orphaned_slug(
                organization_id=organization_id,
                provider=provider,
                provider_organization_id=provider_organization_id,
                slug=provider_role_slug,
                provider_role_id=provider_role_id,
            )
            RoleExternalReference.objects.create(
                organization_id=organization_id,
                role_id=role_id,
                provider=provider,
                provider_organization_id=provider_organization_id,
                provider_role_id=provider_role_id,
                provider_role_slug=provider_role_slug,
                provider_role_name=provider_role_name,
                sync_mode=contracts.RoleSyncMode.PROPOSED,
                match_reason=match_reason,
                last_synced_at=synced_at,
            )
    except IntegrityError as error:
        if external_role_reference_conflict_field(error) is not None:
            return False
        raise
    return True


def _lock_current_reference(
    organization_id: UUID | str, reference: contracts.ExternalRoleReference
) -> RoleExternalReference | None:
    # Provider reads finish outside the transaction. An admin can change the binding while they run.
    return (
        RoleExternalReference.objects.select_for_update()
        .select_related("role")
        .filter(
            organization_id=organization_id,
            role__organization_id=organization_id,
            id=reference.id,
            role_id=reference.role_id,
            sync_mode=reference.sync_mode,
            provider=reference.provider,
            provider_organization_id=reference.provider_organization_id,
            provider_role_id=reference.provider_role_id,
        )
        .first()
    )


@transaction.atomic
def refresh_external_role_reference(
    *,
    organization_id: UUID | str,
    reference: contracts.ExternalRoleReference,
    provider_role_id: str,
    provider_role_slug: str | None,
    provider_role_name: str,
    desired_user_ids: Collection[int],
    synced_at: datetime,
) -> bool:
    row = _lock_current_reference(organization_id, reference)
    if (
        row is None
        or (row.last_synced_at and row.last_synced_at > synced_at)
        or (row.orphaned_at and row.orphaned_at >= synced_at)
    ):
        return False
    _clear_orphaned_slug(
        organization_id=organization_id,
        provider=row.provider,
        provider_organization_id=row.provider_organization_id,
        slug=provider_role_slug,
        provider_role_id=provider_role_id,
    )
    row.provider_role_id = provider_role_id
    row.provider_role_slug = provider_role_slug
    row.provider_role_name = provider_role_name
    row.orphaned_at = None
    row.last_synced_at = synced_at
    row.save(
        update_fields=[
            "provider_role_id",
            "provider_role_slug",
            "provider_role_name",
            "orphaned_at",
            "last_synced_at",
            "updated_at",
        ]
    )
    if row.sync_mode == contracts.RoleSyncMode.AUTO:
        _reconcile_role_memberships(row.role, desired_user_ids)
    return True


@transaction.atomic
def set_external_role_sync(
    *,
    organization_id: UUID | str,
    reference: contracts.ExternalRoleReference,
    sync_mode: contracts.RoleSyncMode,
    desired_user_ids: Collection[int] | None,
    synced_at: datetime | None,
) -> contracts.ExternalRoleReference:
    row = _lock_current_reference(organization_id, reference)
    if row is None or row.updated_at != reference.updated_at:
        raise ExternalRoleSyncConflictError()
    row.sync_mode = sync_mode
    if synced_at is not None:
        row.last_synced_at = synced_at
    try:
        row.save(update_fields=["sync_mode", "last_synced_at", "updated_at"])
    except IntegrityError as error:
        if getattr(getattr(error.__cause__, "diag", None), "constraint_name", None) == "unique_auto_sync_per_role":
            raise ExternalRoleSyncConflictError(
                "This role already syncs with another team. Pause automatic sync for that team first."
            ) from error
        raise
    if desired_user_ids is not None:
        _reconcile_role_memberships(row.role, desired_user_ids)
    return _to_external_role_reference_dto(row)


@transaction.atomic
def mark_external_role_references_orphaned(
    *,
    organization_id: UUID | str,
    reference_ids: Collection[UUID],
    orphaned_at: datetime | None = None,
) -> int:
    stamp = orphaned_at or timezone.now()
    candidates = RoleExternalReference.objects.filter(
        updated_at__lte=stamp,
        organization_id=organization_id,
        role__organization_id=organization_id,
        id__in=reference_ids,
        orphaned_at__isnull=True,
    )
    rows = list(candidates.select_related("role").select_for_update().order_by("role_id", "pk"))
    for row in rows:
        if row.sync_mode == contracts.RoleSyncMode.AUTO:
            _reconcile_role_memberships(row.role, ())
    return candidates.filter(pk__in=[row.pk for row in rows]).update(orphaned_at=stamp, updated_at=timezone.now())


def _reconcile_role_memberships(role: Role, desired_user_ids: Collection[int]) -> None:
    humans = User.objects.humans()
    desired = dict(
        OrganizationMembership.objects.filter(
            organization_id=role.organization_id,
            user__in=humans.filter(id__in=desired_user_ids, is_active=True),
        ).values_list("user_id", "id")
    )
    memberships = RoleMembership.objects.filter(role=role, role__organization_id=role.organization_id, user__in=humans)
    current = dict(memberships.values_list("user_id", "organization_member_id"))
    removed = current.keys() - desired.keys()
    if removed:
        memberships.filter(user_id__in=removed).delete()
    changed = [
        RoleMembership(role=role, user_id=user_id, organization_member_id=member_id)
        for user_id, member_id in desired.items()
        if current.get(user_id) != member_id
    ]
    if changed:
        memberships.bulk_create(
            changed,
            update_conflicts=True,
            unique_fields=["role", "user"],
            update_fields=["organization_member", "updated_at"],
            batch_size=500,
        )
        # bulk_create bypasses the role-membership receivers that invalidate cached access.
        for saved in memberships.filter(user_id__in=[row.user_id for row in changed]):
            saved.role = role
            created = saved.user_id not in current
            post_save.send(
                sender=RoleMembership,
                instance=saved,
                created=created,
                raw=False,
                using=saved._state.db,
                update_fields=None if created else frozenset({"organization_member", "updated_at"}),
            )
