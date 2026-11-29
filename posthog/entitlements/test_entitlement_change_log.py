from datetime import timedelta

from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.entitlements.changes import (
    RecordedEntitlementChange,
    has_unapplied_change,
    latest_entitlement_change_version,
    record_entitlement_change,
)
from posthog.entitlements.contracts import EntitlementReactor, Entitlements
from posthog.entitlements.registry import EntitlementReactorRegistry
from posthog.models.organization import Organization, ProductFeature
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState
from posthog.models.organization_entitlement_change import OrganizationEntitlementChange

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
        "description": "",
        "unit": None,
        "limit": limit,
        "note": None,
        "is_plan_default": False,
    }


class TestEntitlementChangeLog(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Fixture organization")

    def record(
        self,
        previous: list[ProductFeature],
        current: list[ProductFeature],
        *,
        organization: Organization | None = None,
        enabled_reactors: frozenset[str] = frozenset(),
        applied_inline: frozenset[str] = frozenset(),
    ) -> RecordedEntitlementChange:
        return record_entitlement_change(
            str((organization or self.organization).id),
            Entitlements.from_features(previous),
            Entitlements.from_features(current),
            current,
            enabled_reactors=enabled_reactors,
            applied_inline=applied_inline,
            registry=REGISTRY,
        )

    def checkpoint(self, reactor_key: str, features: list[ProductFeature], *, applied_version: int) -> None:
        OrganizationEntitlementAppliedState.objects.create(
            organization=self.organization,
            reactor_key=reactor_key,
            snapshot=Entitlements.from_features(features).to_snapshot(),
            applied_at=timezone.now() - timedelta(hours=1),
            applied_version=applied_version,
        )

    def checkpoints(self) -> dict[str, tuple[object, int | None]]:
        return {
            state.reactor_key: (state.snapshot, state.applied_version)
            for state in OrganizationEntitlementAppliedState.objects.filter(organization=self.organization)
        }

    def test_numbers_changes_per_organization(self) -> None:
        other_organization = Organization.objects.create(name="Other organization")
        first_features = [product_feature("zeta", limit=1), product_feature("alpha")]
        second_features = [product_feature("alpha")]

        first = self.record([], first_features)
        second = self.record(first_features, second_features)
        assert latest_entitlement_change_version(str(other_organization.id)) is None
        other = self.record([], second_features, organization=other_organization)

        assert (first.version, second.version, other.version) == (1, 2, 1)
        assert latest_entitlement_change_version(str(self.organization.id)) == 2
        rows = OrganizationEntitlementChange.objects.filter(organization=self.organization).order_by("version")
        assert [(row.version, row.features, row.changed_keys) for row in rows] == [
            (1, first_features, ["alpha", "zeta"]),
            (2, second_features, ["zeta"]),
        ]

    def test_seeds_a_checkpoint_for_an_enabled_reactor_whose_keys_changed(self) -> None:
        result = self.record(
            [product_feature("fixture", limit=1), product_feature("other", limit=1)],
            [product_feature("fixture", limit=2), product_feature("other", limit=1)],
            enabled_reactors=frozenset({"fixture"}),
        )

        assert result.watched_value_changed is True
        assert self.checkpoints() == {
            "fixture": ([{"key": "fixture", "limit": 1, "unit": None}], result.version - 1),
        }

    @parameterized.expand([("not_applied_inline", frozenset()), ("also_applied_inline", frozenset({"fixture"}))])
    def test_keeps_an_existing_checkpoint(self, _name: str, applied_inline: frozenset[str]) -> None:
        self.checkpoint("fixture", [product_feature("fixture", limit=5)], applied_version=3)

        result = self.record(
            [product_feature("fixture", limit=1)],
            [product_feature("fixture", limit=2)],
            enabled_reactors=frozenset({"fixture"}),
            applied_inline=applied_inline,
        )

        assert result.watched_value_changed is True
        assert self.checkpoints() == {"fixture": ([{"key": "fixture", "limit": 5, "unit": None}], 3)}

    def test_moves_the_checkpoint_of_a_reactor_applied_inline(self) -> None:
        self.checkpoint("fixture", [product_feature("fixture", limit=1)], applied_version=3)
        moved_from = OrganizationEntitlementAppliedState.objects.get(organization=self.organization).applied_at

        result = self.record(
            [product_feature("fixture", limit=1), product_feature("second", limit=1)],
            [product_feature("fixture", limit=2), product_feature("second", limit=2)],
            applied_inline=frozenset({"fixture", "second"}),
        )

        assert result.watched_value_changed is False
        assert self.checkpoints() == {"fixture": ([{"key": "fixture", "limit": 2, "unit": None}], result.version)}
        assert OrganizationEntitlementAppliedState.objects.get(organization=self.organization).applied_at > moved_from

    @parameterized.expand(
        [
            ("snapshot_differs_from_previous", 5, []),
            ("earlier_change_not_applied", 1, ["fixture"]),
        ]
    )
    def test_keeps_a_checkpoint_with_pending_work_applied_inline(
        self, _name: str, checkpoint_limit: int, earlier_changed_keys: list[str]
    ) -> None:
        self.checkpoint("fixture", [product_feature("fixture", limit=checkpoint_limit)], applied_version=0)
        if earlier_changed_keys:
            OrganizationEntitlementChange.objects.create(
                organization=self.organization, version=1, changed_keys=earlier_changed_keys
            )
        kept = OrganizationEntitlementAppliedState.objects.get(organization=self.organization)

        self.record(
            [product_feature("fixture", limit=1)],
            [product_feature("fixture", limit=2)],
            applied_inline=frozenset({"fixture"}),
        )

        assert self.checkpoints() == {"fixture": (kept.snapshot, 0)}
        assert OrganizationEntitlementAppliedState.objects.get(organization=self.organization).applied_at == (
            kept.applied_at
        )

    def test_change_to_unwatched_keys_seeds_nothing(self) -> None:
        result = self.record(
            [product_feature("fixture", limit=1), product_feature("second", limit=1), product_feature("other")],
            [product_feature("fixture", limit=1), product_feature("second", limit=2)],
            enabled_reactors=frozenset({"fixture"}),
        )

        assert result.watched_value_changed is False
        assert self.checkpoints() == {}

    def test_refuses_to_run_outside_a_transaction(self) -> None:
        with patch.object(connections["default"], "in_atomic_block", False), self.assertRaises(RuntimeError):
            self.record([], [product_feature("fixture", limit=1)], enabled_reactors=frozenset({"fixture"}))

        assert not OrganizationEntitlementChange.objects.filter(organization=self.organization).exists()

    @parameterized.expand(
        [
            ("no_applied_version_counts_every_change", {"fixture"}, None, None, True),
            ("later_changes_touch_other_keys", {"other"}, 2, None, False),
            ("one_of_the_keys_changed_later", {"other", "second"}, 1, None, True),
            ("change_is_past_the_upper_bound", {"fixture"}, 1, 2, False),
            ("change_is_at_the_upper_bound", {"other"}, 1, 2, True),
        ]
    )
    def test_has_unapplied_change_respects_versions_and_keys(
        self,
        _name: str,
        feature_keys: set[str],
        after_version: int | None,
        up_to_version: int | None,
        expected: bool,
    ) -> None:
        other_organization = Organization.objects.create(name="Other organization")
        for version, changed_keys in ((1, ["fixture"]), (2, ["other"]), (3, ["fixture"])):
            OrganizationEntitlementChange.objects.create(
                organization=self.organization, version=version, changed_keys=changed_keys
            )
        OrganizationEntitlementChange.objects.create(organization=other_organization, version=4, changed_keys=["other"])

        assert (
            has_unapplied_change(
                str(self.organization.id),
                frozenset(feature_keys),
                after_version=after_version,
                up_to_version=up_to_version,
            )
            is expected
        )
