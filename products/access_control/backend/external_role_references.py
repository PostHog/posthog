from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

from posthog.models import OrganizationMembership

from products.access_control.backend.facade import contracts
from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.role_external_reference import RoleExternalReference


class ExternalRoleReferenceNotFoundError(LookupError):
    """Raised when an external role reference UUID is absent or belongs to another organization."""


def _valid_role_member_user_ids_by_role(*, role_ids: Collection[UUID]) -> dict[UUID, frozenset[int]]:
    if not role_ids:
        return {}
    members_by_role: dict[UUID, set[int]] = defaultdict(set)
    rows = (
        RoleMembership.objects.filter(role_id__in=role_ids).valid_for_authorization().values_list("role_id", "user_id")
    )
    for role_id, user_id in rows:
        members_by_role[role_id].add(user_id)
    return {role_id: frozenset(members_by_role.get(role_id, set())) for role_id in role_ids}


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
        sync_mode=contracts.RoleSyncMode(row.sync_mode),
        role_created_by_sync=row.role_created_by_sync,
        match_reason=row.match_reason,
        orphaned_at=row.orphaned_at,
        last_synced_at=row.last_synced_at,
    )


def list_organization_roles(*, organization_id: UUID | str) -> list[contracts.OrganizationRole]:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    role_rows = list(Role.objects.filter(organization_id=org_id).order_by("name", "id").values_list("id", "name"))
    members_by_role = _valid_role_member_user_ids_by_role(role_ids=[role_id for role_id, _ in role_rows])
    return [
        contracts.OrganizationRole(
            id=role_id,
            name=role_name,
            member_user_ids=members_by_role.get(role_id, frozenset()),
        )
        for role_id, role_name in role_rows
    ]


def list_external_role_references(
    *,
    organization_id: UUID | str,
    provider: str | None = "github",
) -> list[contracts.ExternalRoleReference]:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    qs = RoleExternalReference.objects.filter(organization_id=org_id).select_related("role")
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
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    ref_id = reference_id if isinstance(reference_id, UUID) else UUID(str(reference_id))
    row = RoleExternalReference.objects.filter(organization_id=org_id, id=ref_id).select_related("role").first()
    if row is None:
        raise ExternalRoleReferenceNotFoundError(str(ref_id))
    return _to_external_role_reference_dto(row)


def _clear_colliding_orphaned_slugs(
    *,
    org_id: UUID,
    provider: str,
    provider_organization_id: str,
    provider_role_slug: str | None,
    exclude_id: UUID | None = None,
) -> None:
    if not provider_role_slug:
        return
    qs = RoleExternalReference.objects.filter(
        organization_id=org_id,
        provider=provider,
        provider_organization_id__iexact=provider_organization_id,
        provider_role_slug__iexact=provider_role_slug,
        orphaned_at__isnull=False,
    )
    if exclude_id is not None:
        qs = qs.exclude(id=exclude_id)
    qs.update(provider_role_slug=None)


def upsert_external_role_reference(
    *,
    organization_id: UUID | str,
    input: contracts.UpsertExternalRoleReferenceInput,
) -> contracts.ExternalRoleReference:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    role = Role.objects.filter(organization_id=org_id, id=input.role_id).first()
    if role is None:
        raise ExternalRoleReferenceNotFoundError(str(input.role_id))

    with transaction.atomic():
        row: RoleExternalReference | None = None
        if input.reference_id is not None:
            row = (
                RoleExternalReference.objects.select_for_update()
                .filter(organization_id=org_id, id=input.reference_id)
                .first()
            )
            if row is None:
                raise ExternalRoleReferenceNotFoundError(str(input.reference_id))
        else:
            row = (
                RoleExternalReference.objects.select_for_update()
                .filter(
                    organization_id=org_id,
                    provider=input.provider,
                    provider_organization_id__iexact=input.provider_organization_id,
                    provider_role_id__iexact=input.provider_role_id,
                )
                .order_by("created_at", "id")
                .first()
            )
            if row is None and input.provider_role_slug:
                for candidate in (
                    RoleExternalReference.objects.select_for_update()
                    .filter(
                        organization_id=org_id,
                        provider=input.provider,
                        provider_organization_id__iexact=input.provider_organization_id,
                        provider_role_slug__iexact=input.provider_role_slug,
                    )
                    .order_by("created_at", "id")
                ):
                    if candidate.provider_role_id.isdigit() and input.provider_role_id.isdigit():
                        continue
                    row = candidate
                    break

        _clear_colliding_orphaned_slugs(
            org_id=org_id,
            provider=input.provider,
            provider_organization_id=input.provider_organization_id,
            provider_role_slug=input.provider_role_slug,
            exclude_id=row.id if row is not None else None,
        )

        if row is None:
            row = RoleExternalReference.objects.create(
                organization_id=org_id,
                role=role,
                provider=input.provider,
                provider_organization_id=input.provider_organization_id,
                provider_role_id=input.provider_role_id,
                provider_role_slug=input.provider_role_slug,
                provider_role_name=input.provider_role_name,
                sync_mode=RoleExternalReference.SyncMode(input.sync_mode.value),
                role_created_by_sync=input.role_created_by_sync,
                match_reason=input.match_reason,
                orphaned_at=input.orphaned_at,
                last_synced_at=input.last_synced_at,
            )
        else:
            row.role = role
            row.provider = input.provider
            row.provider_organization_id = input.provider_organization_id
            row.provider_role_id = input.provider_role_id
            row.provider_role_slug = input.provider_role_slug
            row.provider_role_name = input.provider_role_name
            row.sync_mode = RoleExternalReference.SyncMode(input.sync_mode.value)
            row.role_created_by_sync = input.role_created_by_sync
            row.match_reason = input.match_reason
            row.orphaned_at = input.orphaned_at
            row.last_synced_at = input.last_synced_at
            row.save(
                update_fields=[
                    "role",
                    "provider",
                    "provider_organization_id",
                    "provider_role_id",
                    "provider_role_slug",
                    "provider_role_name",
                    "sync_mode",
                    "role_created_by_sync",
                    "match_reason",
                    "orphaned_at",
                    "last_synced_at",
                    "updated_at",
                ]
            )
            row.role = role
    return _to_external_role_reference_dto(row)


def _unique_synced_role_name(
    *,
    org_id: UUID,
    preferred_role_name: str,
    provider_organization_id: str,
    provider_role_slug: str | None,
    provider_role_id: str,
) -> str:
    base = (preferred_role_name.strip() or provider_role_slug or provider_role_id)[:180]
    existing_lower = {
        name.lower() for name in Role.objects.filter(organization_id=org_id).values_list("name", flat=True)
    }
    candidates = [
        base,
        f"{base} ({provider_organization_id})"[:200],
        f"{base} ({provider_organization_id}/{provider_role_slug or provider_role_id})"[:200],
    ]
    for candidate in candidates:
        if candidate.lower() not in existing_lower:
            return candidate
    suffix = 2
    while True:
        candidate = f"{base[:185]} ({suffix})"
        if candidate.lower() not in existing_lower:
            return candidate
        suffix += 1


def create_synced_role_with_reference(
    *,
    organization_id: UUID | str,
    preferred_role_name: str,
    provider: str,
    provider_organization_id: str,
    provider_role_id: str,
    provider_role_slug: str | None,
    provider_role_name: str,
    match_reason: str | None = None,
    synced_at: datetime | None = None,
) -> contracts.ExternalRoleReference:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    effective_synced_at = synced_at if synced_at is not None else timezone.now()
    with transaction.atomic():
        _clear_colliding_orphaned_slugs(
            org_id=org_id,
            provider=provider,
            provider_organization_id=provider_organization_id,
            provider_role_slug=provider_role_slug,
        )
        role_name = _unique_synced_role_name(
            org_id=org_id,
            preferred_role_name=preferred_role_name,
            provider_organization_id=provider_organization_id,
            provider_role_slug=provider_role_slug,
            provider_role_id=provider_role_id,
        )
        try:
            with transaction.atomic():
                role = Role.objects.create(organization_id=org_id, name=role_name)
        except IntegrityError:
            role_name = _unique_synced_role_name(
                org_id=org_id,
                preferred_role_name=f"{preferred_role_name} ({provider_role_id})",
                provider_organization_id=provider_organization_id,
                provider_role_slug=provider_role_slug,
                provider_role_id=provider_role_id,
            )
            role = Role.objects.create(organization_id=org_id, name=role_name)

        reference = RoleExternalReference.objects.create(
            organization_id=org_id,
            role=role,
            provider=provider,
            provider_organization_id=provider_organization_id,
            provider_role_id=provider_role_id,
            provider_role_slug=provider_role_slug,
            provider_role_name=provider_role_name,
            sync_mode=RoleExternalReference.SyncMode.AUTO,
            role_created_by_sync=True,
            match_reason=match_reason,
            orphaned_at=None,
            last_synced_at=effective_synced_at,
        )
        reference.role = role
    return _to_external_role_reference_dto(reference)


def rename_synced_role(
    *,
    organization_id: UUID | str,
    role_id: UUID | str,
    preferred_role_name: str,
    provider_organization_id: str,
    provider_role_slug: str | None,
    provider_role_id: str,
) -> str:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    target_role_id = role_id if isinstance(role_id, UUID) else UUID(str(role_id))
    role = Role.objects.filter(organization_id=org_id, id=target_role_id).first()
    if role is None:
        raise ExternalRoleReferenceNotFoundError(str(target_role_id))
    desired = preferred_role_name.strip()
    if not desired or role.name == desired:
        return role.name
    if not Role.objects.filter(organization_id=org_id, name__iexact=desired).exclude(id=role.id).exists():
        new_name = desired[:200]
    else:
        new_name = _unique_synced_role_name(
            org_id=org_id,
            preferred_role_name=desired,
            provider_organization_id=provider_organization_id,
            provider_role_slug=provider_role_slug,
            provider_role_id=provider_role_id,
        )
    role.name = new_name
    role.save(update_fields=["name"])
    return new_name


def mark_external_role_references_orphaned(
    *,
    organization_id: UUID | str,
    reference_ids: Collection[UUID],
    orphaned_at: datetime | None = None,
) -> int:
    if not reference_ids:
        return 0
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    stamp = orphaned_at if orphaned_at is not None else timezone.now()
    return RoleExternalReference.objects.filter(
        organization_id=org_id,
        id__in=list(reference_ids),
        orphaned_at__isnull=True,
    ).update(orphaned_at=stamp, updated_at=stamp)


def reconcile_role_memberships(
    *,
    organization_id: UUID | str,
    role_id: UUID | str,
    desired_user_ids: Collection[int],
) -> bool:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    target_role_id = role_id if isinstance(role_id, UUID) else UUID(str(role_id))
    if not Role.objects.filter(organization_id=org_id, id=target_role_id).exists():
        raise ExternalRoleReferenceNotFoundError(str(target_role_id))

    org_memberships_by_user: dict[int, UUID] = dict(
        OrganizationMembership.objects.filter(
            organization_id=org_id,
            user_id__in=set(desired_user_ids),
            user__is_active=True,
        ).values_list("user_id", "id")
    )
    wanted_user_ids = set(org_memberships_by_user)

    changed = False
    with transaction.atomic():
        existing_rows = list(
            RoleMembership.objects.select_for_update().filter(
                role_id=target_role_id,
                role__organization_id=org_id,
            )
        )
        existing_by_user: dict[int, RoleMembership] = {row.user_id: row for row in existing_rows}

        for user_id, row in existing_by_user.items():
            if user_id not in wanted_user_ids:
                row.delete()
                changed = True

        for user_id, org_member_id in sorted(org_memberships_by_user.items()):
            existing = existing_by_user.get(user_id)
            if existing is None:
                RoleMembership.objects.create(
                    role_id=target_role_id,
                    user_id=user_id,
                    organization_member_id=org_member_id,
                )
                changed = True
            elif existing.organization_member_id != org_member_id:
                existing.organization_member_id = org_member_id
                existing.save(update_fields=["organization_member", "updated_at"])
                changed = True

    return changed
