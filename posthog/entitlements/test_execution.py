from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, cast

import pytest
from unittest.mock import patch

from django.db import OperationalError, connection, transaction
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

import psycopg
from parameterized import parameterized

from posthog.entitlements.changes import record_entitlement_change
from posthog.entitlements.contracts import EntitlementChange, EntitlementReactor, Entitlements, FeatureEntry
from posthog.entitlements.execution import (
    execute_entitlement_reactor,
    get_behind_reactor_keys,
    list_behind_reactor_keys,
    load_entitlements,
)
from posthog.entitlements.registry import EntitlementReactorRegistry
from posthog.models.events_retention_config import OrganizationEventsRetentionConfig
from posthog.models.organization import Organization, ProductFeature
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState

from ee.billing.billing_manager import BillingManager
from ee.billing.billing_types import BillingStatus

SECOND_REACTOR = EntitlementReactor(
    key="second", feature_flag="second-flag", feature_keys=frozenset({"second"}), react=lambda change: None
)


def fixture_plan(limit: int) -> list[ProductFeature]:
    return [
        {
            "key": "fixture",
            "name": "Fixture",
            "description": "",
            "unit": None,
            "limit": limit,
            "note": None,
            "is_plan_default": False,
        }
    ]


@contextmanager
def flags_on(*flags: str) -> Iterator[None]:
    with patch(
        "posthog.entitlements.flags.feature_enabled_or_false", side_effect=lambda flag, *args, **kwargs: flag in flags
    ):
        yield


class TestEntitlementExecution(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Fixture organization")
        self.effect = OrganizationEventsRetentionConfig.objects.create(
            organization=self.organization, default_events_retention_months=1
        )
        self.changes: list[EntitlementChange] = []

        def react(change: EntitlementChange) -> None:
            self.changes.append(change)
            OrganizationEventsRetentionConfig.objects.using("default").filter(
                organization_id=change.organization_id
            ).update(default_events_retention_months=change.current.limit("fixture"))

        self.registry = EntitlementReactorRegistry(
            reactors=(
                EntitlementReactor(
                    key="fixture", feature_flag="fixture-flag", feature_keys=frozenset({"fixture"}), react=react
                ),
            )
        )
        for target in (
            "posthog.entitlements.execution.get_entitlement_reactor_registry",
            "posthog.entitlements.dispatch.get_entitlement_reactor_registry",
            "ee.billing.billing_manager.get_entitlement_reactor_registry",
        ):
            registry_patch = patch(target, return_value=self.registry)
            registry_patch.start()
            self.addCleanup(registry_patch.stop)

    def checkpoint(
        self, features: list[FeatureEntry], *, reactor_key: str = "fixture", pending_changes: int = 0
    ) -> OrganizationEntitlementAppliedState:
        return OrganizationEntitlementAppliedState.objects.create(
            organization=self.organization,
            reactor_key=reactor_key,
            snapshot=Entitlements.from_features(features).to_snapshot(),
            applied_at=timezone.now(),
            pending_changes=pending_changes,
        )

    def set_source(self, features: list[FeatureEntry]) -> Entitlements:
        Organization.objects.filter(id=self.organization.id).update(available_product_features=features)
        return load_entitlements(str(self.organization.id))

    def record_plan(self, limit: int, *, applied_inline: frozenset[str] = frozenset()) -> None:
        organization_id = str(self.organization.id)
        previous = load_entitlements(organization_id)
        features = fixture_plan(limit)
        Organization.objects.filter(id=self.organization.id).update(available_product_features=features)
        record_entitlement_change(
            organization_id,
            previous,
            Entitlements.from_features(features),
            enabled_reactors=frozenset(),
            applied_inline=applied_inline,
            registry=self.registry,
        )

    def pending_changes(self) -> int:
        return OrganizationEntitlementAppliedState.objects.get(organization=self.organization).pending_changes

    def test_existing_checkpoint_execution_duplicate_and_changed_source(self) -> None:
        organization_id = str(self.organization.id)
        self.checkpoint([{"key": "fixture", "limit": 1}])
        current = self.set_source([{"key": "fixture", "limit": 2}, {"key": "unwatched"}])
        assert get_behind_reactor_keys(organization_id, current) == ["fixture"]
        assert execute_entitlement_reactor(organization_id, "fixture").applied
        first = OrganizationEntitlementAppliedState.objects.get(organization_id=organization_id)
        assert first.snapshot == [{"key": "fixture", "limit": 2, "unit": None}]
        assert self.changes[0] == EntitlementChange(
            organization_id=organization_id,
            previous=Entitlements.from_features([{"key": "fixture", "limit": 1}]),
            current=Entitlements.from_features([{"key": "fixture", "limit": 2}]),
        )
        assert not execute_entitlement_reactor(organization_id, "fixture").applied
        assert OrganizationEntitlementAppliedState.objects.get(pk=first.pk).applied_at == first.applied_at
        self.set_source([{"key": "fixture", "limit": 3}])
        assert execute_entitlement_reactor(organization_id, "fixture").applied
        self.effect.refresh_from_db()
        assert self.effect.default_events_retention_months == 3
        assert self.changes[-1].previous == self.changes[0].current
        assert len(self.changes) == 2

    @parameterized.expand([("first_run_applies", False), ("first_run_fails", True)])
    def test_runs_after_a_change_that_came_back(self, _name: str, first_run_fails: bool) -> None:
        organization_id = str(self.organization.id)
        self.record_plan(1)
        self.checkpoint([{"key": "fixture", "limit": 1}])
        self.record_plan(2)
        self.record_plan(1)

        if first_run_fails:

            def fail(change: EntitlementChange) -> None:
                raise RuntimeError("Fixture reactor failure")

            failing = EntitlementReactorRegistry(reactors=(replace(self.registry.reactors[0], react=fail),))
            with (
                patch("posthog.entitlements.execution.get_entitlement_reactor_registry", return_value=failing),
                self.assertRaisesMessage(RuntimeError, "Fixture reactor failure"),
            ):
                execute_entitlement_reactor(organization_id, "fixture")
            state = OrganizationEntitlementAppliedState.objects.get(organization=self.organization)
            assert (state.snapshot, state.pending_changes) == ([{"key": "fixture", "limit": 1, "unit": None}], 2)

        assert execute_entitlement_reactor(organization_id, "fixture").applied
        assert self.pending_changes() == 0
        assert not execute_entitlement_reactor(organization_id, "fixture").applied
        free = Entitlements.from_features(fixture_plan(1))
        assert self.changes == [EntitlementChange(organization_id=organization_id, previous=free, current=free)]

    def test_runs_again_for_a_change_made_during_the_run(self) -> None:
        organization_id = str(self.organization.id)
        self.record_plan(1)
        self.checkpoint([{"key": "fixture", "limit": 1}])
        self.record_plan(2)

        def change_before_reading(organization_id: str) -> Entitlements:
            self.record_plan(3)
            return load_entitlements(organization_id)

        with patch("posthog.entitlements.execution.load_entitlements", side_effect=change_before_reading):
            assert execute_entitlement_reactor(organization_id, "fixture").applied
        assert self.pending_changes() == 1
        assert execute_entitlement_reactor(organization_id, "fixture").applied
        assert self.pending_changes() == 0
        assert [change.current.limit("fixture") for change in self.changes] == [3, 3]

    def test_a_reactor_run_lets_the_next_inline_change_move_the_checkpoint(self) -> None:
        self.record_plan(1)
        self.checkpoint([{"key": "fixture", "limit": 1}])
        self.record_plan(2)
        assert execute_entitlement_reactor(str(self.organization.id), "fixture").applied

        self.record_plan(3, applied_inline=frozenset({"fixture"}))

        state = OrganizationEntitlementAppliedState.objects.get(organization=self.organization)
        assert (state.snapshot, state.pending_changes) == ([{"key": "fixture", "limit": 3, "unit": None}], 0)

    def test_checkpoint_noop_ignores_unwatched_changes_but_not_removal(self) -> None:
        current = self.set_source([{"key": "fixture", "limit": 1}, {"key": "unwatched", "limit": 2}])
        self.checkpoint([{"key": "fixture", "limit": 1}])
        organization_id = str(self.organization.id)
        with self.assertNumQueries(1):
            assert get_behind_reactor_keys(organization_id, current) == []
        assert not execute_entitlement_reactor(organization_id, "fixture").applied
        current = self.set_source([{"key": "unwatched", "limit": 9}])
        assert get_behind_reactor_keys(organization_id, current) == ["fixture"]
        assert execute_entitlement_reactor(organization_id, "fixture").applied
        self.effect.refresh_from_db()
        assert self.effect.default_events_retention_months is None
        assert OrganizationEntitlementAppliedState.objects.get(organization_id=organization_id).snapshot == []

    def test_lists_a_reactor_with_pending_changes(self) -> None:
        current = self.set_source([{"key": "fixture", "limit": 1}])
        self.checkpoint([{"key": "fixture", "limit": 1}], pending_changes=1)

        assert get_behind_reactor_keys(str(self.organization.id), current) == ["fixture"]

    def test_empty_source_is_ignored_even_with_a_nonempty_checkpoint(self) -> None:
        self.set_source([{"key": "fixture", "limit": 1}])
        self.checkpoint([{"key": "fixture", "limit": 1}])
        current = self.set_source([])
        with self.assertNumQueries(0):
            assert get_behind_reactor_keys(str(self.organization.id), current) == []
        assert not execute_entitlement_reactor(str(self.organization.id), "fixture").applied
        assert self.changes == []
        assert OrganizationEntitlementAppliedState.objects.get(organization=self.organization).snapshot == [
            {"key": "fixture", "limit": 1, "unit": None}
        ]

    def test_workflow_list_skips_behind_reactor_whose_flag_is_off(self) -> None:
        organization_id = str(self.organization.id)
        self.checkpoint([{"key": "fixture", "limit": 1}])
        self.checkpoint([], reactor_key=SECOND_REACTOR.key)
        current = self.set_source([{"key": "fixture", "limit": 2}, {"key": "second"}])
        registry = EntitlementReactorRegistry(reactors=(*self.registry.reactors, SECOND_REACTOR))
        with patch("posthog.entitlements.execution.get_entitlement_reactor_registry", return_value=registry):
            assert get_behind_reactor_keys(organization_id, current) == ["fixture", "second"]
            with flags_on("fixture-flag"):
                assert list_behind_reactor_keys(organization_id) == ["fixture"]

    @parameterized.expand(
        [
            ("enabled", ["fixture-flag"], [{"key": "fixture", "limit": 2}], True),
            ("disabled", [], [{"key": "fixture", "limit": 2}], False),
            ("only_another_reactor_enabled", ["second-flag"], [{"key": "fixture", "limit": 2}], False),
            ("presentation", ["fixture-flag"], [{"key": "fixture", "limit": 1, "name": "Renamed"}], False),
            ("unwatched", ["fixture-flag"], [{"key": "fixture", "limit": 1}, {"key": "other"}], False),
            ("empty", ["fixture-flag"], [], False),
        ]
    )
    def test_writer_initializes_only_changed_reactors_on_enabled_path(
        self, _name: str, enabled_flags: list[str], features: list[dict[str, Any]], creates_checkpoint: bool
    ) -> None:
        self.set_source([{"key": "fixture", "limit": 1}])
        self.organization.refresh_from_db()
        registry = EntitlementReactorRegistry(reactors=(*self.registry.reactors, SECOND_REACTOR))
        with (
            patch("ee.billing.billing_manager.get_entitlement_reactor_registry", return_value=registry),
            flags_on(*enabled_flags),
        ):
            BillingManager(None).update_org_details(
                self.organization, cast(BillingStatus, {"customer": {"available_product_features": features}})
            )
        snapshots = list(
            OrganizationEntitlementAppliedState.objects.filter(organization=self.organization).values_list(
                "snapshot", flat=True
            )
        )
        assert snapshots == ([[{"key": "fixture", "limit": 1, "unit": None}]] if creates_checkpoint else [])
        self.organization.refresh_from_db()
        assert self.organization.available_product_features == (features or [{"key": "fixture", "limit": 1}])

    def test_writer_does_not_replace_checkpoint_advanced_by_reactor(self) -> None:
        self.set_source([{"key": "fixture", "limit": 1}])
        self.organization.refresh_from_db()
        self.checkpoint([{"key": "fixture", "limit": 1}])
        self.set_source([{"key": "fixture", "limit": 2}])
        assert execute_entitlement_reactor(str(self.organization.id), "fixture").applied
        applied = OrganizationEntitlementAppliedState.objects.get(organization=self.organization)
        with flags_on("fixture-flag"):
            BillingManager(None).update_org_details(
                self.organization,
                cast(BillingStatus, {"customer": {"available_product_features": [{"key": "fixture", "limit": 3}]}}),
            )
        preserved = OrganizationEntitlementAppliedState.objects.get(organization=self.organization)
        assert preserved.snapshot == [{"key": "fixture", "limit": 2, "unit": None}]
        assert preserved.applied_at == applied.applied_at
        assert get_behind_reactor_keys(str(self.organization.id), load_entitlements(str(self.organization.id))) == [
            "fixture"
        ]

    def test_writer_rolls_back_source_when_checkpoint_insert_fails(self) -> None:
        previous_features: list[FeatureEntry] = [{"key": "fixture", "limit": 1}]
        self.set_source(previous_features)
        self.organization.refresh_from_db()
        bulk_create = QuerySet.bulk_create

        def fail_after_insert(queryset: QuerySet, *args: Any, **kwargs: Any) -> Any:
            result = bulk_create(queryset, *args, **kwargs)
            if queryset.model is OrganizationEntitlementAppliedState:
                raise RuntimeError("Checkpoint insert failed")
            return result

        with (
            flags_on("fixture-flag"),
            patch.object(QuerySet, "bulk_create", fail_after_insert),
            self.assertRaisesMessage(RuntimeError, "Checkpoint insert failed"),
        ):
            BillingManager(None).update_org_details(
                self.organization,
                cast(BillingStatus, {"customer": {"available_product_features": [{"key": "fixture", "limit": 2}]}}),
            )
        self.organization.refresh_from_db()
        assert self.organization.available_product_features == previous_features
        assert not OrganizationEntitlementAppliedState.objects.filter(organization=self.organization).exists()


class TestReactorTransaction(TransactionTestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Fixture organization")
        Organization.objects.filter(id=self.organization.id).update(
            available_product_features=[{"key": "fixture", "limit": 2}]
        )
        self.effect = OrganizationEventsRetentionConfig.objects.create(
            organization=self.organization, default_events_retention_months=1
        )
        self.checkpoint = OrganizationEntitlementAppliedState.objects.create(
            organization=self.organization,
            reactor_key="fixture",
            snapshot=[{"key": "fixture", "limit": 1, "unit": None}],
            applied_at=timezone.now(),
        )
        self.lock_timeouts: list[str] = []
        self.fail_after_write = False
        registry = EntitlementReactorRegistry(
            reactors=(
                EntitlementReactor(
                    key="fixture", feature_flag="fixture-flag", feature_keys=frozenset({"fixture"}), react=self.react
                ),
            )
        )
        registry_patch = patch("posthog.entitlements.execution.get_entitlement_reactor_registry", return_value=registry)
        registry_patch.start()
        self.addCleanup(registry_patch.stop)

    def react(self, change: EntitlementChange) -> None:
        self.lock_timeouts.append(self.lock_timeout())
        OrganizationEventsRetentionConfig.objects.filter(organization_id=change.organization_id).update(
            default_events_retention_months=change.current.limit("fixture")
        )
        if self.fail_after_write:
            raise RuntimeError("Fixture failure after product write")

    def lock_timeout(self) -> str:
        with connection.cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            return cursor.fetchone()[0]

    def assert_persisted_limit(self, limit: int) -> None:
        self.effect.refresh_from_db()
        self.checkpoint.refresh_from_db()
        assert self.effect.default_events_retention_months == limit
        assert self.checkpoint.snapshot == [{"key": "fixture", "limit": limit, "unit": None}]

    def test_rejects_outer_transaction_before_reactor_writes(self) -> None:
        with self.assertRaisesMessage(RuntimeError, "durable atomic block cannot be nested"), transaction.atomic():
            execute_entitlement_reactor(str(self.organization.id), "fixture")
        assert self.lock_timeouts == []
        self.assert_persisted_limit(1)
        assert execute_entitlement_reactor(str(self.organization.id), "fixture").applied
        self.assert_persisted_limit(2)

    @parameterized.expand([("commit", False), ("rollback", True)])
    def test_timeout_does_not_escape_reactor_transaction(self, _name: str, fail_after_write: bool) -> None:
        previous_timeout = self.lock_timeout()
        self.fail_after_write = fail_after_write
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '17s'")
            if fail_after_write:
                with self.assertRaisesMessage(RuntimeError, "Fixture failure after product write"):
                    execute_entitlement_reactor(str(self.organization.id), "fixture")
            else:
                assert execute_entitlement_reactor(str(self.organization.id), "fixture").applied
            assert self.lock_timeouts == ["5s"]
            assert self.lock_timeout() == "17s"
            self.assert_persisted_limit(1 if fail_after_write else 2)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, false)", [previous_timeout])

    @parameterized.expand([("advisory",), ("checkpoint",)])
    @pytest.mark.timeout(30)
    def test_lock_contention_rolls_back_and_can_retry(self, lock_kind: str) -> None:
        previous_timeout = self.lock_timeout()
        with psycopg.connect(**connection.get_connection_params()) as blocker:
            with blocker.transaction():
                if lock_kind == "advisory":
                    blocker.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        [f"entitlement-reactor:{self.organization.id}:fixture"],
                    )
                else:
                    blocker.execute(
                        "SELECT id FROM posthog_organizationentitlementappliedstate WHERE id = %s FOR UPDATE",
                        [self.checkpoint.id],
                    )
                blocker_timeout = blocker.execute("SHOW lock_timeout").fetchone()
                with self.assertRaises(OperationalError) as error:
                    execute_entitlement_reactor(str(self.organization.id), "fixture")
                assert isinstance(error.exception.__cause__, psycopg.errors.LockNotAvailable)
                assert self.lock_timeout() == previous_timeout
                assert blocker.execute("SHOW lock_timeout").fetchone() == blocker_timeout
                self.assert_persisted_limit(1)
        assert execute_entitlement_reactor(str(self.organization.id), "fixture").applied
        self.assert_persisted_limit(2)
        assert self.lock_timeouts == ["5s"] * (2 if lock_kind == "checkpoint" else 1)
