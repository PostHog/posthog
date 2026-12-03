from datetime import timedelta

from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.entitlements.changes import record_entitlement_change
from posthog.entitlements.contracts import EntitlementReactor, Entitlements
from posthog.entitlements.registry import EntitlementReactorRegistry
from posthog.models.organization import Organization, ProductFeature
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState

REGISTRY = EntitlementReactorRegistry(
    reactors=tuple(
        EntitlementReactor(
            key=key, feature_flag=f"{key}-flag", feature_keys=frozenset({key}), react=lambda change: None
        )
        for key in ("fixture", "second")
    )
)


def product_feature(key: str, limit: int | None = None) -> ProductFeature:
    return {
        "key": key,
        "name": key.title(),
        "description": f"{key.title()} description",
        "unit": None,
        "limit": limit,
        "note": None,
        "is_plan_default": False,
    }


class TestRecordEntitlementChange(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Fixture organization")

    def record(
        self,
        previous: list[ProductFeature],
        current: list[ProductFeature],
        *,
        enabled_reactors: frozenset[str] = frozenset(),
        applied_inline: frozenset[str] = frozenset(),
    ) -> bool:
        return record_entitlement_change(
            str(self.organization.id),
            Entitlements.from_features(previous),
            Entitlements.from_features(current),
            enabled_reactors=enabled_reactors,
            applied_inline=applied_inline,
            registry=REGISTRY,
        )

    def checkpoint(
        self, reactor_key: str, features: list[ProductFeature], *, pending_changes: int = 0
    ) -> OrganizationEntitlementAppliedState:
        return OrganizationEntitlementAppliedState.objects.create(
            organization=self.organization,
            reactor_key=reactor_key,
            snapshot=Entitlements.from_features(features).to_snapshot(),
            applied_at=timezone.now() - timedelta(hours=1),
            pending_changes=pending_changes,
        )

    def checkpoints(self) -> dict[str, tuple[object, int]]:
        return {
            state.reactor_key: (state.snapshot, state.pending_changes)
            for state in OrganizationEntitlementAppliedState.objects.filter(organization=self.organization)
        }

    def test_seeds_a_checkpoint_for_an_enabled_reactor_whose_keys_changed(self) -> None:
        watched_value_changed = self.record(
            [product_feature("fixture", limit=1), product_feature("other", limit=1)],
            [product_feature("fixture", limit=2), product_feature("other", limit=1)],
            enabled_reactors=frozenset({"fixture"}),
        )

        assert watched_value_changed is True
        assert self.checkpoints() == {"fixture": ([{"key": "fixture", "limit": 1, "unit": None}], 1)}

    def test_change_outside_enabled_reactors_writes_nothing(self) -> None:
        self.checkpoint("fixture", [product_feature("fixture", limit=1)])

        watched_value_changed = self.record(
            [product_feature("fixture", limit=1), product_feature("second", limit=1), product_feature("other")],
            [product_feature("fixture", limit=1), product_feature("second", limit=2)],
            enabled_reactors=frozenset({"fixture"}),
        )

        assert watched_value_changed is False
        assert self.checkpoints() == {"fixture": ([{"key": "fixture", "limit": 1, "unit": None}], 0)}

    @parameterized.expand(
        [
            ("enabled", 5, 0, frozenset({"fixture"}), frozenset()),
            ("enabled_and_applied_inline", 1, 0, frozenset({"fixture"}), frozenset({"fixture"})),
            ("applied_inline_with_pending_work", 1, 1, frozenset(), frozenset({"fixture"})),
            ("applied_inline_from_another_snapshot", 5, 0, frozenset(), frozenset({"fixture"})),
        ]
    )
    def test_counts_the_change_on_an_existing_checkpoint(
        self,
        _name: str,
        checkpoint_limit: int,
        pending_changes: int,
        enabled_reactors: frozenset[str],
        applied_inline: frozenset[str],
    ) -> None:
        kept = self.checkpoint(
            "fixture", [product_feature("fixture", limit=checkpoint_limit)], pending_changes=pending_changes
        )

        watched_value_changed = self.record(
            [product_feature("fixture", limit=1)],
            [product_feature("fixture", limit=2)],
            enabled_reactors=enabled_reactors,
            applied_inline=applied_inline,
        )

        assert watched_value_changed is bool(enabled_reactors)
        assert self.checkpoints() == {"fixture": (kept.snapshot, pending_changes + 1)}
        assert OrganizationEntitlementAppliedState.objects.get(pk=kept.pk).applied_at == kept.applied_at

    def test_moves_a_current_checkpoint_of_a_reactor_applied_inline(self) -> None:
        moved_from = self.checkpoint("fixture", [product_feature("fixture", limit=1)]).applied_at

        watched_value_changed = self.record(
            [product_feature("fixture", limit=1), product_feature("second", limit=1)],
            [product_feature("fixture", limit=2), product_feature("second", limit=2)],
            applied_inline=frozenset({"fixture", "second"}),
        )

        assert watched_value_changed is False
        assert self.checkpoints() == {"fixture": ([{"key": "fixture", "limit": 2, "unit": None}], 0)}
        assert OrganizationEntitlementAppliedState.objects.get(organization=self.organization).applied_at > moved_from

    @parameterized.expand([("new_feature", [product_feature("fixture", limit=1)]), ("no_change", [])])
    def test_refuses_to_run_outside_a_transaction(self, _name: str, current: list[ProductFeature]) -> None:
        with patch.object(connections["default"], "in_atomic_block", False), self.assertRaises(RuntimeError):
            self.record([], current, enabled_reactors=frozenset({"fixture"}))

        assert self.checkpoints() == {}
