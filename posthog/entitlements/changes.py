from django.db import connections
from django.db.models import Max
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.entitlements.contracts import Entitlements
from posthog.entitlements.registry import EntitlementReactorRegistry, get_entitlement_reactor_registry
from posthog.models.organization import ProductFeature
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState
from posthog.models.organization_entitlement_change import OrganizationEntitlementChange


@frozen
class RecordedEntitlementChange:
    version: int
    watched_value_changed: bool


def record_entitlement_change(
    organization_id: str,
    previous: Entitlements,
    current: Entitlements,
    features: list[ProductFeature],
    *,
    enabled_reactors: frozenset[str],
    applied_inline: frozenset[str],
    registry: EntitlementReactorRegistry | None = None,
) -> RecordedEntitlementChange:
    # The caller's save holds the organization row lock until commit, so concurrent writers
    # read the highest version one after another.
    if not connections["default"].in_atomic_block:
        raise RuntimeError("record_entitlement_change must run in the transaction that saves the organization")
    registry = registry if registry is not None else get_entitlement_reactor_registry()
    version = (latest_entitlement_change_version(organization_id) or 0) + 1
    OrganizationEntitlementChange.objects.using("default").create(
        organization_id=organization_id,
        version=version,
        features=features,
        changed_keys=sorted(previous.changed_keys(current)),
    )

    applied_at = timezone.now()
    seeded = [
        OrganizationEntitlementAppliedState(
            organization_id=organization_id,
            reactor_key=reactor.key,
            snapshot=previous.restricted_to(reactor.feature_keys).to_snapshot(),
            applied_at=applied_at,
            applied_version=version - 1,
        )
        for reactor in registry
        if reactor.key in enabled_reactors
        and previous.restricted_to(reactor.feature_keys) != current.restricted_to(reactor.feature_keys)
    ]
    if seeded:
        OrganizationEntitlementAppliedState.objects.using("default").bulk_create(seeded, ignore_conflicts=True)

    for reactor in registry:
        if reactor.key not in applied_inline - enabled_reactors:
            continue
        # The inline path applies only this change. A checkpoint with older pending work stays where it is,
        # so the reactor or the repair sweep still applies that work.
        checkpoint = OrganizationEntitlementAppliedState.objects.using("default").filter(
            organization_id=organization_id,
            reactor_key=reactor.key,
            snapshot=previous.restricted_to(reactor.feature_keys).to_snapshot(),
        )
        state = checkpoint.first()
        if state is None or has_unapplied_change(
            organization_id, reactor.feature_keys, after_version=state.applied_version, up_to_version=version - 1
        ):
            continue
        checkpoint.filter(applied_version=state.applied_version).update(
            snapshot=current.restricted_to(reactor.feature_keys).to_snapshot(),
            applied_version=version,
            applied_at=applied_at,
        )

    return RecordedEntitlementChange(version=version, watched_value_changed=bool(seeded))


def latest_entitlement_change_version(organization_id: str) -> int | None:
    return (
        OrganizationEntitlementChange.objects.using("default")
        .filter(organization_id=organization_id)
        .aggregate(latest=Max("version"))["latest"]
    )


def has_unapplied_change(
    organization_id: str, feature_keys: frozenset[str], *, after_version: int | None, up_to_version: int | None = None
) -> bool:
    changes = OrganizationEntitlementChange.objects.using("default").filter(
        organization_id=organization_id,
        version__gt=after_version or 0,
        changed_keys__has_any_keys=list(feature_keys),
    )
    if up_to_version is not None:
        changes = changes.filter(version__lte=up_to_version)
    return changes.exists()
