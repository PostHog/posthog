from django.db import connections
from django.db.models import F
from django.utils import timezone

from posthog.entitlements.contracts import Entitlements
from posthog.entitlements.registry import EntitlementReactorRegistry, get_entitlement_reactor_registry
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState


def record_entitlement_change(
    organization_id: str,
    previous: Entitlements,
    current: Entitlements,
    *,
    enabled_reactors: frozenset[str],
    applied_inline: frozenset[str],
    registry: EntitlementReactorRegistry | None = None,
) -> bool:
    if not connections["default"].in_atomic_block:
        raise RuntimeError("record_entitlement_change must run in the transaction that saves the organization")
    registry = registry if registry is not None else get_entitlement_reactor_registry()
    changed = [
        reactor
        for reactor in registry
        if previous.restricted_to(reactor.feature_keys) != current.restricted_to(reactor.feature_keys)
    ]
    if not changed:
        return False

    applied_at = timezone.now()
    checkpoints = OrganizationEntitlementAppliedState.objects.using("default").filter(organization_id=organization_id)
    seeded = [
        OrganizationEntitlementAppliedState(
            organization_id=organization_id,
            reactor_key=reactor.key,
            snapshot=previous.restricted_to(reactor.feature_keys).to_snapshot(),
            applied_at=applied_at,
        )
        for reactor in changed
        if reactor.key in enabled_reactors
    ]
    if seeded:
        OrganizationEntitlementAppliedState.objects.using("default").bulk_create(seeded, ignore_conflicts=True)

    counted_reactor_keys: list[str] = []
    for reactor in changed:
        # The inline path covers only this change, so a checkpoint with pending work must not move.
        if reactor.key in applied_inline - enabled_reactors and checkpoints.filter(
            reactor_key=reactor.key,
            snapshot=previous.restricted_to(reactor.feature_keys).to_snapshot(),
            pending_changes=0,
        ).update(snapshot=current.restricted_to(reactor.feature_keys).to_snapshot(), applied_at=applied_at):
            continue
        counted_reactor_keys.append(reactor.key)
    checkpoints.filter(reactor_key__in=counted_reactor_keys).update(pending_changes=F("pending_changes") + 1)
    return any(reactor.key in enabled_reactors for reactor in changed)
