import threading
from collections.abc import Callable
from types import SimpleNamespace

from posthog.test.base import APIBaseTest, NonAtomicBaseTest
from unittest.mock import patch

from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.api.utils import ServiceRequest
from posthog.exceptions import Conflict
from posthog.models import Team
from posthog.test.waiting import wait_until

from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer
from products.feature_flags.backend.dependency_formats import dependency_ids, reaches_more_flags_than
from products.feature_flags.backend.facade.api import update_flag
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def _depends_on(*flag_ids: int, rollout_percentage: int = 100) -> dict:
    return {
        "groups": [
            {
                "properties": [
                    {"key": str(flag_id), "type": "flag", "value": "true", "operator": "flag_evaluates_to"}
                    for flag_id in flag_ids
                ],
                "rollout_percentage": rollout_percentage,
            }
        ]
    }


def _limit_reachable_dependencies(limit: int):
    return patch("products.feature_flags.backend.api.feature_flag.MAX_REACHABLE_FLAG_DEPENDENCIES", limit)


class TestFeatureFlagDependencyRuntime(APIBaseTest):
    def _flag(
        self, key: str, runtime: str | None, filters: dict | list | None = None, active: bool = True
    ) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            key=key,
            active=active,
            evaluation_runtime=runtime,
            filters=filters or {"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def _chain(self, length: int) -> FeatureFlag:
        flag = self._flag("chain_0", "all")
        for i in range(1, length):
            flag = self._flag(f"chain_{i}", "all", filters=_depends_on(flag.id))
        return flag

    def _patch(self, flag: FeatureFlag, data: dict):
        return self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", data, format="json")

    @parameterized.expand(
        [
            ("server_on_client", "server", "client", False),
            ("client_on_server", "client", "server", False),
            ("all_on_client", "all", "client", False),
            ("all_on_server", "all", "server", False),
            ("unset_on_client", None, "client", False),
            ("server_on_server", "server", "server", True),
            ("client_on_all", "client", "all", True),
            ("server_on_unset", "server", None, True),
            ("all_on_all", "all", "all", True),
        ]
    )
    def test_create_checks_dependency_runtime(
        self, _name: str, dependent_runtime: str | None, dependency_runtime: str | None, allowed: bool
    ) -> None:
        dependency = self._flag("dependency", dependency_runtime)
        payload: dict = {"key": "dependent", "filters": _depends_on(dependency.id)}
        if dependent_runtime is not None:
            payload["evaluation_runtime"] = dependent_runtime

        response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/", payload, format="json")

        if allowed:
            assert response.status_code == status.HTTP_201_CREATED, response.json()
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "filters"
            assert f"Cannot depend on flag (ID: {dependency.id})" in response.json()["detail"]
            assert "'dependency'" not in response.json()["detail"]

    @parameterized.expand([("keeping_the_dependency", True), ("removing_the_dependency", False)])
    def test_changing_runtime_checks_the_flags_own_dependencies(self, _name: str, keep_dependency: bool) -> None:
        dependency = self._flag("dependency", "client")
        dependent = self._flag("dependent", "client", filters=_depends_on(dependency.id))
        data: dict = {"evaluation_runtime": "server"}
        if not keep_dependency:
            data["filters"] = _depends_on()

        response = self._patch(dependent, data)

        if keep_dependency:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "evaluation_runtime"
            assert response.json()["code"] == "dependency_runtime_mismatch"
            dependent.refresh_from_db()
            assert dependent.evaluation_runtime == "client"
        else:
            assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            ("hides_from_active_dependent", "client", True, False),
            ("matches_active_dependent", "server", True, True),
            ("hides_from_disabled_dependent", "client", False, True),
        ]
    )
    def test_changing_runtime_checks_dependents(
        self, _name: str, new_runtime: str, dependent_active: bool, allowed: bool
    ) -> None:
        dependency = self._flag("dependency", "all")
        self._flag("dependent", "server", filters=_depends_on(dependency.id), active=dependent_active)

        response = self._patch(dependency, {"evaluation_runtime": new_runtime})

        if allowed:
            assert response.status_code == status.HTTP_200_OK, response.json()
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "evaluation_runtime"
            assert "dependent" not in response.json()["detail"]
            assert "1 flag(s)" in response.json()["detail"]

    @parameterized.expand(
        [
            ("null_properties", {"groups": [{"properties": None, "rollout_percentage": 100}]}),
            ("scalar_groups", {"groups": "all"}),
            ("null_groups", {"groups": None}),
        ]
    )
    def test_changing_runtime_tolerates_unrelated_flag_with_legacy_filters(self, _name: str, filters: dict) -> None:
        flag = self._flag("flag", "all")
        self._flag("legacy", "all", filters=filters)

        response = self._patch(flag, {"evaluation_runtime": "client"})

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            ("unrelated_field", "server", True, lambda _: {"name": "Renamed"}),
            (
                "same_dependency_new_rollout",
                "server",
                True,
                lambda dep_id: {"filters": _depends_on(dep_id, rollout_percentage=50)},
            ),
            ("unset_to_all", None, True, lambda _: {"evaluation_runtime": "all"}),
        ]
    )
    def test_existing_mismatched_dependency_does_not_block_other_edits(
        self, _name: str, dependent_runtime: str | None, dependent_active: bool, data_for: Callable[[int], dict]
    ) -> None:
        dependency = self._flag("dependency", "client")
        dependent = self._flag(
            "dependent", dependent_runtime, filters=_depends_on(dependency.id), active=dependent_active
        )

        response = self._patch(dependent, data_for(dependency.id))

        assert response.status_code == status.HTTP_200_OK, response.json()

    def _enable_object_access_controls(self) -> None:
        from posthog.constants import AvailableFeature

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

    def test_unreadable_dependency_looks_like_a_missing_flag(self) -> None:
        from posthog.models.organization import OrganizationMembership

        from products.access_control.backend.models.access_control import AccessControl

        self._enable_object_access_controls()
        secret = self._flag("secret_dependency", "client")
        AccessControl.objects.create(
            resource="feature_flag", resource_id=secret.id, team=self.team, access_level="none"
        )
        missing_id = secret.id + 1000
        self.client.force_login(self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER))
        dependent = self._flag("dependent", "server")

        hidden = self._patch(dependent, {"filters": _depends_on(secret.id)})
        absent = self._patch(dependent, {"filters": _depends_on(missing_id)})

        assert hidden.status_code == absent.status_code == status.HTTP_400_BAD_REQUEST, (hidden.json(), absent.json())
        assert hidden.json()["detail"] == f"Flag dependency references non-existent flag with ID {secret.id}"
        assert absent.json()["detail"] == f"Flag dependency references non-existent flag with ID {missing_id}"
        assert "secret_dependency" not in str(hidden.json())
        for key in ("type", "code", "attr"):
            assert hidden.json()[key] == absent.json()[key]

    def test_unreadable_disabled_dependency_is_reported_as_missing(self) -> None:
        from posthog.models.organization import OrganizationMembership

        from products.access_control.backend.models.access_control import AccessControl

        self._enable_object_access_controls()
        disabled = self._flag("hidden_disabled", "all", active=False)
        AccessControl.objects.create(
            resource="feature_flag", resource_id=disabled.id, team=self.team, access_level="none"
        )
        self.client.force_login(self._create_user("member2@posthog.com", level=OrganizationMembership.Level.MEMBER))
        dependent = self._flag("dependent_on_disabled", "all")

        response = self._patch(dependent, {"filters": _depends_on(disabled.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == f"Flag dependency references non-existent flag with ID {disabled.id}"
        assert "hidden_disabled" not in str(response.json())

    def test_stored_dependency_on_a_deleted_flag_does_not_block_edits_like_a_hidden_one(self) -> None:
        deleted = self._flag("deleted_dependency", "all")
        dependent = self._flag("dependent", "all", filters=_depends_on(deleted.id))
        FeatureFlag.objects.filter(pk=deleted.pk).update(deleted=True)

        response = self._patch(dependent, {"filters": _depends_on(deleted.id, rollout_percentage=50)})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def _hidden_flag_as_member(
        self, key: str, runtime: str, filters: dict | list | None = None, active: bool = True
    ) -> FeatureFlag:
        from posthog.models.organization import OrganizationMembership

        from products.access_control.backend.models.access_control import AccessControl

        self._enable_object_access_controls()
        hidden = self._flag(key, runtime, filters=filters, active=active)
        AccessControl.objects.create(
            resource="feature_flag", resource_id=hidden.id, team=self.team, access_level="none"
        )
        self.client.force_login(self._create_user(f"{key}@posthog.com", level=OrganizationMembership.Level.MEMBER))
        return hidden

    @parameterized.expand([("disable", {"active": False}), ("delete", {"deleted": True})])
    def test_blocked_write_does_not_name_an_unreadable_dependent(self, _name: str, data: dict) -> None:
        target = self._flag("readable_target", "all")
        hidden = self._hidden_flag_as_member("secret_dependent_key", "all", filters=_depends_on(target.id))

        response = self._patch(target, data)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "secret_dependent_key" not in str(response.json())
        assert f"ID: {hidden.id}" not in str(response.json())
        assert "other flags you don't have access to" in response.json()["detail"]
        assert "1 flag" not in response.json()["detail"]
        target.refresh_from_db()
        assert target.active and not target.deleted

    def test_bulk_delete_does_not_name_or_count_unreadable_dependents(self) -> None:
        target = self._flag("readable_target", "all")
        self._hidden_flag_as_member("secret_dependent_key", "all", filters=_depends_on(target.id))

        response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/bulk_delete/", {"ids": [target.id]})

        assert response.status_code == status.HTTP_200_OK, response.json()
        reason = response.json()["errors"][0]["reason"]
        assert "secret_dependent_key" not in reason
        assert reason.endswith("other flags you don't have access to")
        assert "more" not in reason

    @parameterized.expand([("hidden_flag_disabled", False), ("hidden_flag_active", True)])
    def test_enabling_a_flag_does_not_depend_on_the_state_of_an_unreadable_dependency(
        self, _name: str, hidden_active: bool
    ) -> None:
        hidden = self._hidden_flag_as_member("secret_state_key", "all", active=hidden_active)
        dependent = self._flag("readable_dependent", "all", filters=_depends_on(hidden.id), active=False)

        response = self._patch(dependent, {"active": True})

        assert response.status_code == status.HTTP_200_OK, response.json()
        dependent.refresh_from_db()
        assert dependent.active

    def test_enabling_checks_the_disabled_dependencies_the_write_leaves_in_place(self) -> None:
        self._enable_object_access_controls()
        readable_disabled = self._flag("readable_disabled", "all", active=False)
        removed_disabled = self._flag("removed_disabled", "all", active=False)
        dependent = self._flag(
            "dependent", "all", filters=_depends_on(readable_disabled.id, removed_disabled.id), active=False
        )

        refused = self._patch(dependent, {"active": True, "filters": _depends_on(readable_disabled.id)})
        removed = self._patch(
            dependent, {"active": True, "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]}}
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert "readable_disabled" in refused.json()["detail"]
        assert "removed_disabled" not in refused.json()["detail"]
        assert removed.status_code == status.HTTP_200_OK, removed.json()

    def test_enabling_without_filters_skips_the_formats_behind_an_unreadable_dependency(self) -> None:
        hidden = self._hidden_flag_as_member("secret_v2_key", "all", filters={"version": 2})
        readable = self._flag("readable_middle", "all", filters=_depends_on(hidden.id))
        dependent = self._flag("dependent", "all", filters=_depends_on(readable.id), active=False)

        response = self._patch(dependent, {"active": True})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_adding_a_dependency_with_a_missing_dependency_behind_it_is_rejected(self) -> None:
        gone = self._flag("gone", "all")
        middle = self._flag("middle", "all", filters=_depends_on(gone.id))
        FeatureFlag.objects.filter(pk=gone.pk).delete()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "new_dependent", "filters": _depends_on(middle.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert str(gone.id) in response.json()["detail"]

    def test_malformed_filters_on_an_unreadable_flag_do_not_break_an_unrelated_edit(self) -> None:
        hidden = self._hidden_flag_as_member("secret_malformed_key", "all", filters=[1])
        readable = self._flag("readable_dependent", "all", filters=_depends_on(hidden.id))

        response = self._patch(readable, {"filters": _depends_on(hidden.id, rollout_percentage=50)})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_dependent_flags_endpoint_omits_unreadable_dependents(self) -> None:
        target = self._flag("readable_target", "all")
        self._hidden_flag_as_member("secret_dependent_key", "all", filters=_depends_on(target.id))

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{target.id}/dependent_flags/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == []

    @parameterized.expand(
        [("rollout_edit_over_stored_dependency", False), ("adding_a_readable_flag_that_depends_on_it", True)]
    )
    def test_unreadable_dependency_the_write_does_not_add_does_not_block_edits(
        self, _name: str, through_readable_flag: bool
    ) -> None:
        hidden = self._hidden_flag_as_member("hidden_dependency", "all")
        if through_readable_flag:
            middle = self._flag("readable_middle", "all", filters=_depends_on(hidden.id))
            dependent = self._flag("dependent", "server")
            data = {"filters": _depends_on(middle.id)}
        else:
            dependent = self._flag("dependent", "server", filters=_depends_on(hidden.id))
            data = {"filters": _depends_on(hidden.id, rollout_percentage=50)}

        response = self._patch(dependent, data)

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("mismatched", "client"), ("compatible", "all")])
    def test_runtime_change_skips_an_unreadable_stored_dependency(self, _name: str, hidden_runtime: str) -> None:
        hidden = self._hidden_flag_as_member("hidden_dependency", hidden_runtime)
        dependent = self._flag("dependent", "client", filters=_depends_on(hidden.id))

        response = self._patch(dependent, {"evaluation_runtime": "server"})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_runtime_change_still_rejects_adding_an_unreadable_dependency(self) -> None:
        hidden = self._hidden_flag_as_member("hidden_dependency", "all")
        dependent = self._flag("dependent", "client")

        response = self._patch(dependent, {"evaluation_runtime": "server", "filters": _depends_on(hidden.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == f"Flag dependency references non-existent flag with ID {hidden.id}"

    def test_enabling_checks_the_stored_dependencies_runtime(self) -> None:
        dependency = self._flag("dependency", "all")
        dependent = self._flag("dependent", "server", filters=_depends_on(dependency.id), active=False)
        dependency.evaluation_runtime = "client"
        dependency.save()

        response = self._patch(dependent, {"active": True})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "client-side only" in response.json()["detail"]
        dependent.refresh_from_db()
        assert not dependent.active

    def test_disabling_ignores_a_mismatched_stored_dependency(self) -> None:
        dependency = self._flag("dependency", "client")
        dependent = self._flag("dependent", "server", filters=_depends_on(dependency.id))

        response = self._patch(dependent, {"active": False})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_enabling_skips_an_unreadable_stored_dependency(self) -> None:
        hidden = self._hidden_flag_as_member("hidden_dependency", "client")
        dependent = self._flag("dependent", "server", filters=_depends_on(hidden.id), active=False)

        response = self._patch(dependent, {"active": True})

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("space", " {id}"), ("underscore", "{id}_0"), ("arabic_digit", "٧")])
    def test_adding_a_non_canonical_flag_reference_is_rejected(self, _name: str, template: str) -> None:
        target = self._flag("target", "all")
        dependent = self._flag("dependent", "all")
        key = template.format(id=target.id)
        filters = {
            "groups": [{"properties": [{"key": key, "type": "flag", "value": "true"}], "rollout_percentage": 100}]
        }

        response = self._patch(dependent, {"filters": filters})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "must reference flag IDs" in response.json()["detail"]

    @parameterized.expand(
        [("hidden_flag_is_disabled", 0), ("disabled_flag_behind_it", 1), ("disabled_flag_behind_a_readable_flag", 2)]
    )
    def test_disabled_flag_in_a_stored_hidden_dependency_reveals_nothing_on_an_edit(
        self, _name: str, hops_behind_hidden: int
    ) -> None:
        hidden = self._hidden_flag_as_member("hidden_disabled_dependency", "all")
        if hops_behind_hidden == 0:
            hidden.active = False
        else:
            behind = self._flag("disabled_behind_hidden", "all", active=False)
            if hops_behind_hidden == 2:
                behind = self._flag("readable_behind_hidden", "all", filters=_depends_on(behind.id))
            hidden.filters = _depends_on(behind.id)
        hidden.save()
        dependent = self._flag("dependent_on_hidden", "all", filters=_depends_on(hidden.id))

        response = self._patch(dependent, {"filters": _depends_on(hidden.id, rollout_percentage=50)})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_runtime_change_ignores_a_dependent_the_caller_cannot_read(self) -> None:
        dependent = self._hidden_flag_as_member("hidden_dependent", "server")
        dependent.filters = _depends_on(self._flag("target", "all").id)
        dependent.save()
        target = FeatureFlag.objects.get(key="target", team=self.team)

        response = self._patch(target, {"evaluation_runtime": "client"})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_cycle_through_an_unreadable_flag_is_rejected_without_naming_it(self) -> None:
        hidden = self._hidden_flag_as_member("hidden_cycle_flag", "all")
        target = self._flag("target", "all")
        hidden.filters = _depends_on(target.id)
        hidden.save()
        middle = self._flag("readable_middle", "all", filters=_depends_on(hidden.id))

        response = self._patch(target, {"filters": _depends_on(middle.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"].startswith("Circular dependency detected")
        assert "hidden_cycle_flag" not in str(response.json())

    def test_flag_reached_through_a_hidden_flag_is_still_checked_through_a_readable_one(self) -> None:
        disabled = self._flag("disabled_behind_shared", "all", active=False)
        shared = self._flag("shared", "all", filters=_depends_on(disabled.id))
        hidden = self._hidden_flag_as_member("hidden_route", "all", filters=_depends_on(shared.id))
        # The walk follows dependencies in key order, so the route through the hidden flag reaches `shared` first.
        first_route = self._flag("a_route", "all", filters=_depends_on(hidden.id))
        second_route = self._flag("b_route", "all", filters=_depends_on(shared.id))
        dependent = self._flag("dependent", "all")

        response = self._patch(dependent, {"filters": _depends_on(first_route.id, second_route.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "disabled flag 'disabled_behind_shared'" in response.json()["detail"]

    @parameterized.expand(
        [
            ("at_the_limit", 3, status.HTTP_200_OK, None),
            ("over_the_limit", 4, status.HTTP_400_BAD_REQUEST, "too_many_flag_dependencies"),
        ]
    )
    def test_reachable_dependency_limit(
        self, _name: str, chain_length: int, expected_status: int, expected_code: str | None
    ) -> None:
        chain_end = self._chain(chain_length)
        top = self._flag("top", "all")

        with _limit_reachable_dependencies(3):
            response = self._patch(top, {"filters": _depends_on(chain_end.id)})

        assert response.status_code == expected_status, response.json()
        assert response.json().get("code") == expected_code

    @parameterized.expand([("cycle_sorts_first", "a_cycle", "z_chain"), ("cycle_sorts_last", "z_cycle", "a_chain")])
    def test_reachable_dependency_limit_does_not_depend_on_key_order(
        self, _name: str, cycle_prefix: str, chain_prefix: str
    ) -> None:
        cycle_start = self._flag(f"{cycle_prefix}_0", "all")
        cycle_end = self._flag(f"{cycle_prefix}_1", "all", filters=_depends_on(cycle_start.id))
        cycle_start.filters = _depends_on(cycle_end.id)
        cycle_start.save()
        chain_end = self._flag(
            f"{chain_prefix}_1", "all", filters=_depends_on(self._flag(f"{chain_prefix}_0", "all").id)
        )
        top = self._flag("top", "all")

        with _limit_reachable_dependencies(3):
            response = self._patch(top, {"filters": _depends_on(cycle_end.id, chain_end.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "too_many_flag_dependencies"

    def test_reachable_dependency_limit_counts_references_to_missing_flags(self) -> None:
        dangling = self._flag("dangling", "all")
        dangling.filters = _depends_on(*range(10_000_001, 10_000_005))
        dangling.save()
        top = self._flag("top", "all")

        with _limit_reachable_dependencies(3):
            response = self._patch(top, {"filters": _depends_on(dangling.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "too_many_flag_dependencies"

    def test_reachable_dependency_limit_counts_flags_behind_a_hidden_flag(self) -> None:
        chain_end = self._chain(3)
        hidden = self._hidden_flag_as_member("hidden_mid", "all", filters=_depends_on(chain_end.id))
        route = self._flag("route", "all", filters=_depends_on(hidden.id))
        top = self._flag("top", "all")

        with _limit_reachable_dependencies(3):
            response = self._patch(top, {"filters": _depends_on(route.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "too_many_flag_dependencies"

    def test_reachable_dependency_count_reads_ids_left_after_a_partial_batch(self) -> None:
        dependencies = [
            self._flag(f"wide_{i}", "all", filters=_depends_on(self._flag(f"child_{i}", "all").id)) for i in range(3)
        ]

        with patch("products.feature_flags.backend.dependency_formats.DEPENDENCY_BATCH_SIZE", 2):
            reaches = reaches_more_flags_than(
                _depends_on(*[flag.id for flag in dependencies]), 5, project_id=self.team.project_id
            )

        assert reaches

    @parameterized.expand(
        [
            ("rollout_edit", None, None, False, False, None),
            ("group_only_rollout_edit", 0, 0, False, False, None),
            ("moving_a_dependency_into_group_targeting", None, 0, False, False, None),
            ("restoring_a_disabled_flag_with_its_filters", None, None, False, True, None),
            ("adding_a_dependency", None, None, True, False, "too_many_flag_dependencies"),
            ("adding_a_group_only_dependency", 0, 0, True, False, "too_many_flag_dependencies"),
        ]
    )
    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_reachable_dependency_limit_applies_only_to_writes_that_add_a_dependency(
        self,
        _name: str,
        stored_group_type_index: int | None,
        group_type_index: int | None,
        add_dependency: bool,
        restore: bool,
        expected_code: str | None,
    ) -> None:
        leaves = [self._flag(f"leaf_{i}", "all").id for i in range(4)]
        extra = self._flag("extra", "all")
        stored = _depends_on(*leaves)
        stored["groups"][0]["aggregation_group_type_index"] = stored_group_type_index
        top = self._flag("top", "all", filters=stored, active=not restore)
        if restore:
            FeatureFlag.objects.filter(pk=top.pk).update(deleted=True)
            top.refresh_from_db()
        filters = _depends_on(*leaves, *([extra.id] if add_dependency else []), rollout_percentage=50)
        filters["groups"][0]["aggregation_group_type_index"] = group_type_index
        data: dict = {"filters": filters, **({"deleted": False} if restore else {})}

        with _limit_reachable_dependencies(3):
            response = self._patch(top, data)

        expected_status = status.HTTP_400_BAD_REQUEST if expected_code else status.HTTP_200_OK
        assert response.status_code == expected_status, response.json()
        assert response.json().get("code") == expected_code

    @parameterized.expand(
        [("group_only_write", None), ("enabling_without_filters", True), ("enabling_with_a_string", "true")]
    )
    def test_reachable_dependency_limit_applies_to_format_only_walks(
        self, _name: str, active: bool | str | None
    ) -> None:
        chain_end = self._chain(4)
        if active is None:
            top = self._flag("top", "all")
            filters = _depends_on(chain_end.id)
            filters["groups"][0]["aggregation_group_type_index"] = 0
            data: dict = {"filters": filters}
        else:
            top = self._flag("top", "all", filters=_depends_on(chain_end.id), active=False)
            data = {"active": active}

        with _limit_reachable_dependencies(3):
            response = self._patch(top, data)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "too_many_flag_dependencies" in str(response.json())

    @parameterized.expand([("cycle_walk", None), ("format_walk", 0)])
    def test_dependency_walk_stops_at_the_limit_when_the_graph_grows_after_the_count(
        self, _name: str, group_type_index: int | None
    ) -> None:
        chain_end = self._chain(4)
        top = self._flag("top", "all")
        filters = _depends_on(chain_end.id)
        filters["groups"][0]["aggregation_group_type_index"] = group_type_index

        with (
            _limit_reachable_dependencies(3),
            patch("products.feature_flags.backend.api.feature_flag.reaches_more_flags_than", return_value=False),
        ):
            response = self._patch(top, {"filters": filters})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "too_many_flag_dependencies"

    def test_enabling_counts_a_stored_cycle_back_to_the_flag_once(self) -> None:
        source = self._flag("source", "all", active=False)
        chain_end = self._flag("chain_0", "all", filters=_depends_on(source.id))
        for i in range(1, 3):
            chain_end = self._flag(f"chain_{i}", "all", filters=_depends_on(chain_end.id))
        FeatureFlag.objects.filter(pk=source.pk).update(filters=_depends_on(chain_end.id))
        source.refresh_from_db()

        with _limit_reachable_dependencies(3):
            response = self._patch(source, {"active": True})

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("condition_index", False), ("inherited_flag_index", True)])
    def test_moving_a_group_only_reference_into_person_targeting_checks_for_cycles(
        self, _name: str, inherited: bool
    ) -> None:
        source = self._flag("source", "all")
        target = self._flag("target", "all", filters=_depends_on(source.id))
        group_only = _depends_on(target.id)
        if inherited:
            group_only["aggregation_group_type_index"] = 0
        else:
            group_only["groups"][0]["aggregation_group_type_index"] = 0
        FeatureFlag.objects.filter(pk=source.pk).update(filters=group_only)
        source.refresh_from_db()
        person = _depends_on(target.id)
        person["groups"][0]["aggregation_group_type_index"] = None

        response = self._patch(source, {"filters": person})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"].startswith("Circular dependency detected")

    @parameterized.expand(
        [
            ("enabling_with_the_filters_it_read", False, True, status.HTTP_409_CONFLICT),
            ("restoring_with_the_active_value_it_read", True, True, status.HTTP_409_CONFLICT),
            ("restoring_without_dependencies", True, False, status.HTTP_200_OK),
        ]
    )
    def test_stale_save_that_keeps_unwalked_stored_dependencies_conflicts(
        self, _name: str, restore: bool, has_dependencies: bool, expected_status: int
    ) -> None:
        top = self._flag("top", "all", active=False)
        read = self._patch(top, {"filters": _depends_on()}).json()
        original = {"filters": read["filters"], "active": False, "deleted": restore}
        stored = _depends_on(self._chain(4).id) if has_dependencies else read["filters"]
        FeatureFlag.objects.filter(pk=top.pk).update(
            deleted=restore, active=restore, filters=stored, version=read["version"] + 1
        )
        change = {"deleted": False, "active": False} if restore else {"active": True, "filters": read["filters"]}

        response = self._patch(top, {"version": read["version"], "original_flag": original, **change})

        assert response.status_code == expected_status, response.json()
        top.refresh_from_db()
        saved = expected_status == status.HTTP_200_OK
        assert (top.active, top.deleted) == ((True, False) if saved else (restore, restore))

    def test_service_write_reads_its_version_from_the_request_body(self) -> None:
        flag = self._flag("flag", "all", active=False)
        FeatureFlag.objects.filter(pk=flag.pk).update(version=2)
        flag.refresh_from_db()

        update_flag(
            flag, {"version": 1, "active": True, "original_flag": {"active": True}}, team=self.team, user=self.user
        )

        flag.refresh_from_db()
        assert flag.active

    @parameterized.expand([("rollout_edit", False), ("enabling_without_filters", True)])
    def test_write_that_adds_an_edge_to_the_locked_row_conflicts(self, _name: str, enabling: bool) -> None:
        source = self._flag("source", "all", active=not enabling)
        target = self._flag("target", "all")
        plain = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        source.filters = plain if enabling else _depends_on(target.id)
        source.save()
        serializer = FeatureFlagSerializer(
            source,
            data={"active": True} if enabling else {"filters": _depends_on(target.id, rollout_percentage=50)},
            partial=True,
            context={
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
                "request": ServiceRequest(self.user),
            },
        )
        serializer.is_valid(raise_exception=True)
        if enabling:
            FeatureFlag.objects.filter(pk=source.pk).update(filters=_depends_on(target.id))
        else:
            FeatureFlag.objects.filter(pk=source.pk).update(filters=plain)
            FeatureFlag.objects.filter(pk=target.pk).update(filters=_depends_on(source.id))

        with self.assertRaises(Conflict):
            serializer.save()

        source.refresh_from_db()
        assert source.active is not enabling
        assert list(dependency_ids(source.filters)) == ([target.id] if enabling else [])

    def test_repeated_stored_reference_to_a_deleted_flag_costs_one_lookup(self) -> None:
        deleted = self._flag("deleted_dependency", "all")
        dependent = self._flag("dependent", "all", filters=_depends_on(deleted.id))
        FeatureFlag.objects.filter(pk=deleted.pk).update(deleted=True)

        def queries_for(repeats: int) -> int:
            filters = _depends_on(deleted.id, rollout_percentage=50)
            filters["groups"][0]["properties"] *= repeats
            dependent.filters = filters
            dependent.save()
            with CaptureQueriesContext(connection) as queries:
                response = self._patch(dependent, {"filters": filters})
            assert response.status_code == status.HTTP_200_OK, response.json()
            return len(queries)

        queries_for(1)
        assert queries_for(20) == queries_for(1)

    @parameterized.expand(
        [
            ("person", None, 0, "missing"),
            ("group_only", 0, 0, "missing"),
            ("person_naming_too_many_flags", None, 3, "too_many_flag_dependencies"),
            ("group_only_naming_too_many_flags", 0, 3, "too_many_flag_dependencies"),
        ]
    )
    def test_adding_an_unreadable_flag_over_the_limit_is_reported_as_missing(
        self, _name: str, group_type_index: int | None, missing_references: int, expected: str
    ) -> None:
        chain_end = self._chain(4)
        hidden = self._hidden_flag_as_member("hidden_over_limit", "all", filters=_depends_on(chain_end.id))
        dependent = self._flag("dependent", "all")
        filters = _depends_on(hidden.id, *range(10_000_001, 10_000_001 + missing_references))
        filters["groups"][0]["aggregation_group_type_index"] = group_type_index

        with _limit_reachable_dependencies(3):
            response = self._patch(dependent, {"filters": filters})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        if expected == "missing":
            assert response.json()["detail"] == f"Flag dependency references non-existent flag with ID {hidden.id}"
        else:
            assert response.json()["code"] == expected

    def test_stored_cycle_below_the_limit_is_reported(self) -> None:
        cycle_start = self._flag("cycle_0", "all")
        cycle_end = self._flag("cycle_1", "all", filters=_depends_on(cycle_start.id))
        cycle_start.filters = _depends_on(cycle_end.id)
        cycle_start.save()
        top = self._flag("top", "all")

        response = self._patch(top, {"filters": _depends_on(cycle_end.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"].startswith("Circular dependency detected")

    @parameterized.expand([("added", False), ("stored", True)])
    def test_each_dependency_is_validated_once_per_save(self, _name: str, stored: bool) -> None:
        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        leaf = self._flag("leaf", "all")
        middle = self._flag("middle", "all", filters=_depends_on(leaf.id))
        filters = {"groups": _depends_on(middle.id, leaf.id)["groups"] * 3}
        top = self._flag("top", "all", filters=filters if stored else None)

        with patch.object(
            FeatureFlagSerializer,
            "_validate_flag_reference",
            autospec=True,
            side_effect=FeatureFlagSerializer._validate_flag_reference,
        ) as validations:
            response = self._patch(top, {"filters": filters})

        assert response.status_code == status.HTTP_200_OK, response.json()
        validated = sorted(str(call.args[1]) for call in validations.call_args_list)
        assert validated == sorted([str(middle.id), str(leaf.id)])

    def test_validation_queries_grow_with_flags_not_paths(self) -> None:
        def queries_to_resave_top(prefix: str, depth: int, width: int = 4) -> tuple[int, int]:
            layer = [self._flag(f"{prefix}_0_{i}", "all") for i in range(width)]
            for level in range(1, depth):
                filters = _depends_on(*[flag.id for flag in layer])
                if level == 2:
                    layer = [self._hidden_flag_as_member(f"{prefix}_{level}_{i}", "all", filters) for i in range(width)]
                else:
                    layer = [self._flag(f"{prefix}_{level}_{i}", "all", filters=filters) for i in range(width)]
            # The stored filters leave out one dependency, so the save adds it and runs the full walk.
            top = self._flag(f"{prefix}_top", "all", filters=_depends_on(*[flag.id for flag in layer[:-1]]))
            # Each expansion in the cycle walk reads its flag's dependency IDs once.
            with (
                CaptureQueriesContext(connection) as context,
                patch(
                    "products.feature_flags.backend.api.feature_flag.flag_dependency_ids", wraps=dependency_ids
                ) as id_reads,
            ):
                response = self._patch(
                    top, {"filters": _depends_on(*[flag.id for flag in layer], rollout_percentage=50)}
                )
            assert response.status_code == status.HTTP_200_OK, response.json()
            return len(context.captured_queries), id_reads.call_count

        layered_queries, layered_reads = queries_to_resave_top("layered", depth=5)
        baseline_queries, baseline_reads = queries_to_resave_top("shallow", depth=1)

        extra_flags = 4 * 4
        assert layered_queries - baseline_queries <= 3 * extra_flags // 2
        assert layered_reads - baseline_reads <= 3 * extra_flags // 2

    @parameterized.expand([("zero_padded", "0{id}"), ("plus_sign", "+{id}")])
    def test_runtime_change_finds_a_dependent_with_a_padded_or_signed_reference(
        self, _name: str, template: str
    ) -> None:
        target = self._flag("target", "all")
        dependent = self._flag("padded_dependent", "server")
        dependent.filters = {
            "groups": [
                {
                    "properties": [{"key": template.format(id=target.id), "type": "flag", "value": "true"}],
                    "rollout_percentage": 100,
                }
            ]
        }
        dependent.save()

        response = self._patch(target, {"evaluation_runtime": "client"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "evaluation_runtime"
        assert "1 flag(s)" in response.json()["detail"]

    def test_readable_dependency_shows_its_runtime_to_a_member(self) -> None:
        from posthog.models.organization import OrganizationMembership

        self._enable_object_access_controls()
        dependency = self._flag("dependency", "client")
        self.client.force_login(self._create_user("member3@posthog.com", level=OrganizationMembership.Level.MEMBER))
        dependent = self._flag("dependent", "server")

        response = self._patch(dependent, {"filters": _depends_on(dependency.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "client-side only" in response.json()["detail"]

    def test_adding_a_mismatched_dependency_next_to_an_existing_one_is_rejected(self) -> None:
        old_dependency = self._flag("old_dependency", "client")
        new_dependency = self._flag("new_dependency", "client")
        dependent = self._flag("dependent", "server", filters=_depends_on(old_dependency.id))

        response = self._patch(dependent, {"filters": _depends_on(old_dependency.id, new_dependency.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert f"Cannot depend on flag (ID: {new_dependency.id})" in response.json()["detail"]
        assert "new_dependency" not in response.json()["detail"]

    def test_stale_write_checks_dependencies_against_the_runtime_it_saves(self) -> None:
        dependency = self._flag("dependency", "server")
        flag = self._flag("flag", "server")
        stale_flag = {"evaluation_runtime": "server", "filters": flag.filters}
        flag.evaluation_runtime = "client"
        flag.version = 2
        flag.save()

        response = self._patch(
            flag,
            {
                "version": 1,
                "evaluation_runtime": "server",
                "filters": _depends_on(dependency.id),
                "original_flag": stale_flag,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "client-side only" in response.json()["detail"] or "server-side only" in response.json()["detail"]
        flag.refresh_from_db()
        assert flag.evaluation_runtime == "client"
        assert flag.filters == stale_flag["filters"]

    @parameterized.expand([("plus_sign", "+{id}"), ("zero_padded", "0{id}")])
    def test_stored_non_canonical_reference_does_not_block_a_filter_edit(self, _name: str, template: str) -> None:
        target = self._flag("target", "all")

        def depends_on_key(rollout_percentage: int) -> dict:
            filters = _depends_on(target.id, rollout_percentage=rollout_percentage)
            filters["groups"][0]["properties"][0]["key"] = template.format(id=target.id)
            return filters

        dependent = self._flag("dependent", "all", filters=depends_on_key(100))

        response = self._patch(dependent, {"filters": depends_on_key(50)})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_stale_description_edit_that_echoes_an_old_runtime_still_saves(self) -> None:
        flag = self._flag("flag", "client")
        stale_flag = {"evaluation_runtime": "client", "name": flag.name}
        flag.evaluation_runtime = "server"
        flag.version = 2
        flag.save()
        self._flag("server_dependent", "server", filters=_depends_on(flag.id))

        response = self._patch(
            flag,
            {"version": 1, "evaluation_runtime": "client", "name": "new", "original_flag": stale_flag},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.evaluation_runtime == "server"
        assert flag.name == "new"

    def test_oversized_and_mixed_case_references(self) -> None:
        dependency = self._flag("dependency", "SERVER")
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "dependent", "evaluation_runtime": "server", "filters": _depends_on(dependency.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        oversized = _depends_on(dependency.id)
        oversized["groups"][0]["properties"][0]["key"] = "9" * 4301
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "oversized", "filters": oversized},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    @parameterized.expand([("older_version", 1), ("version_the_other_write_saved", 2)])
    def test_stale_write_checks_dependencies_against_the_row_it_saves(self, _name: str, request_version: int) -> None:
        from types import SimpleNamespace

        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "client")
        flag = self._flag("flag", "client")
        loaded_before_the_other_write = FeatureFlag.objects.get(pk=flag.pk)
        FeatureFlag.objects.filter(pk=flag.pk).update(evaluation_runtime="server", version=2)
        body = {
            "version": request_version,
            "filters": _depends_on(dependency.id),
            "original_flag": {"filters": loaded_before_the_other_write.filters},
        }
        request = SimpleNamespace(user=self.user, data=body, method="PATCH", META={})
        serializer = FeatureFlagSerializer(
            instance=loaded_before_the_other_write,
            data=body,
            partial=True,
            context={
                "request": request,
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        assert serializer.is_valid(), serializer.errors

        with self.assertRaises(ValidationError):
            serializer.save()

        flag.refresh_from_db()
        assert flag.filters != _depends_on(dependency.id)

    def test_batch_dependents_match_every_zero_padded_reference(self) -> None:
        from products.feature_flags.backend.api.feature_flag import find_dependent_flags_batch

        first, second, unreferenced = (
            self._flag("first", "all"),
            self._flag("second", "all"),
            self._flag("third", "all"),
        )

        def depends_on_key(key: str) -> dict:
            return {
                "groups": [{"properties": [{"key": key, "type": "flag", "value": "true"}], "rollout_percentage": 100}]
            }

        padded = self._flag("padded", "all", filters=depends_on_key(f"00{first.id}"))
        plain = self._flag("plain", "all", filters=depends_on_key(str(second.id)))
        signed = self._flag("signed", "all", filters=depends_on_key(f"+{first.id}"))
        self._flag("misspelled", "all", filters=depends_on_key(f"{unreferenced.id}_0"))
        # One row naming two flags, one of them spelled the way the flags service does not read.
        both = self._flag(
            "both",
            "all",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(second.id), "type": "flag", "value": "true"},
                            {"key": f"{unreferenced.id}_0", "type": "flag", "value": "true"},
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        self._flag("prefix", "all", filters=depends_on_key(f"{unreferenced.id}0"))

        result = find_dependent_flags_batch([first, second, unreferenced])

        assert {fid: [f.id for f in flags] for fid, flags in result.items()} == {
            first.id: [padded.id, signed.id],
            second.id: [both.id, plain.id],
            unreferenced.id: [],
        }

    def test_correcting_an_unresolvable_stored_reference_checks_the_runtime(self) -> None:
        target = self._flag("target", "client")
        unresolvable = _depends_on(target.id)
        unresolvable["groups"][0]["properties"][0]["key"] = f"{target.id}_0"
        dependent = self._flag("dependent", "server", filters=unresolvable)

        response = self._patch(dependent, {"filters": _depends_on(target.id)})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "dependency_runtime_mismatch"

    def test_restoring_a_flag_checks_the_runtime_of_its_stored_dependencies(self) -> None:
        from products.feature_flags.backend.facade.api import validate_flag_restorable

        dependency = self._flag("dependency", "all")
        dependent = self._flag("dependent", "server", filters=_depends_on(dependency.id))
        FeatureFlag.objects.filter(pk=dependent.pk).update(deleted=True)
        FeatureFlag.objects.filter(pk=dependency.pk).update(evaluation_runtime="client")

        with self.assertRaises(ValidationError) as raised:
            validate_flag_restorable(dependent.id, team_id=self.team.id, user=self.user)

        assert "client-side only" in str(raised.exception.detail)

    def test_turning_a_flag_off_while_changing_its_runtime_does_not_check_stored_dependencies(self) -> None:
        dependency = self._flag("dependency", "client")
        flag = self._flag("flag", "client", filters=_depends_on(dependency.id))

        response = self._patch(flag, {"active": False, "evaluation_runtime": "server"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert not flag.active
        assert flag.evaluation_runtime == "server"

    def test_replay_without_a_version_in_its_request_body_still_checks_the_runtime(self) -> None:
        from types import SimpleNamespace

        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "client")
        flag = self._flag("flag", "server", filters=_depends_on(dependency.id), active=False)
        FeatureFlag.objects.filter(pk=flag.pk).update(version=2)
        serializer = FeatureFlagSerializer(
            instance=FeatureFlag.objects.get(pk=flag.pk),
            data={"version": 1, "active": True},
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data={"active": True}, method="PATCH", META={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )

        assert not serializer.is_valid()
        assert "client-side only" in str(serializer.errors)

    def test_write_without_a_version_checks_dependencies_against_the_row_it_saves(self) -> None:
        from types import SimpleNamespace

        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "client")
        flag = self._flag("flag", "client")
        loaded_before_the_other_write = FeatureFlag.objects.get(pk=flag.pk)
        FeatureFlag.objects.filter(pk=flag.pk).update(evaluation_runtime="server", version=2)
        body = {"filters": _depends_on(dependency.id)}
        serializer = FeatureFlagSerializer(
            instance=loaded_before_the_other_write,
            data=body,
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data=body, method="PATCH", META={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        assert serializer.is_valid(), serializer.errors

        with self.assertRaises(ValidationError):
            serializer.save()

        flag.refresh_from_db()
        assert flag.filters != body["filters"]

    @parameterized.expand(
        [
            ("null_groups", {"groups": None}),
            ("null_properties", {"groups": [{"properties": None, "rollout_percentage": 100}]}),
        ]
    )
    def test_replacing_malformed_stored_filters_saves(self, _name: str, stored_filters: dict) -> None:
        flag = self._flag("flag", "all", filters=stored_filters)

        response = self._patch(flag, {"filters": {"groups": [{"properties": [], "rollout_percentage": 100}]}})

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_an_unchanged_non_canonical_reference_in_a_dependency_does_not_block_an_edit(self) -> None:
        c = self._flag("c", "all")
        legacy = _depends_on(c.id)
        legacy["groups"][0]["properties"][0]["key"] = f"+{c.id}"
        b = self._flag("b", "all", filters=legacy)
        a = self._flag("a", "all", filters=_depends_on(b.id))

        response = self._patch(a, {"filters": _depends_on(b.id, rollout_percentage=50)})

        assert response.status_code == status.HTTP_200_OK, response.json()


class TestFeatureFlagDependencyRuntimeLocking(NonAtomicBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The flush after each test removes the class-level organization, team and user.
        if not Team.objects.filter(pk=self.team.pk).exists():
            type(self).setUpTestData()

    def _waits_on_a_lock(self, thread: threading.Thread, timeout: float = 10) -> bool:
        """Poll until a database backend waits on a row lock. False when the thread ends first or the wait times out."""
        waiting = False

        def lock_wait_seen() -> bool:
            nonlocal waiting
            if not thread.is_alive():
                return True
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                )
                waiting = cursor.fetchone() is not None
            return waiting

        try:
            wait_until(lock_wait_seen, timeout=timeout, interval=0.05)
        except AssertionError:
            return False
        return waiting

    def _flag(self, key: str, runtime: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            key=key,
            evaluation_runtime=runtime,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def test_a_definition_change_locks_its_dependents_before_the_flag(self) -> None:
        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependent = self._flag("dependent", "all")
        dependency = self._flag("dependency", "all")
        FeatureFlag.objects.filter(pk=dependent.pk).update(filters=_depends_on(dependency.id))
        body = {"filters": {"groups": [{"properties": [], "rollout_percentage": 50}]}}
        serializer = FeatureFlagSerializer(
            instance=FeatureFlag.objects.get(pk=dependency.pk),
            data=body,
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data=body, method="PATCH", META={}, headers={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        assert serializer.is_valid(), serializer.errors
        holding, release = threading.Event(), threading.Event()
        outcome: dict = {}

        def hold_the_dependent() -> None:
            try:
                with transaction.atomic():
                    FeatureFlag.objects.select_for_update().get(pk=dependent.pk)
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        def edit_the_dependency() -> None:
            try:
                serializer.save()
                outcome["saved"] = True
            except Exception as error:
                outcome["error"] = repr(error)
            finally:
                connection.close()

        holder = threading.Thread(target=hold_the_dependent)
        writer = threading.Thread(target=edit_the_dependency)
        holder.start()
        assert holding.wait(timeout=30)
        writer.start()
        blocked = self._waits_on_a_lock(writer)
        try:
            # The writer waits on the dependent, so it must not hold the dependency's row meanwhile.
            with transaction.atomic():
                FeatureFlag.objects.select_for_update(nowait=True).get(pk=dependency.pk)
        finally:
            release.set()
            holder.join(timeout=30)
            writer.join(timeout=30)

        assert blocked, "the write did not wait for the dependent's row"
        assert outcome == {"saved": True}

    def test_lock_flag_for_write_locks_the_dependency_and_the_dependent_with_the_flag(self) -> None:
        from django.db import OperationalError

        from products.feature_flags.backend.api.feature_flag import lock_flag_for_write

        dependency = self._flag("dependency", "all")
        middle = self._flag("middle", "all")
        dependent = self._flag("dependent", "all")
        FeatureFlag.objects.filter(pk=middle.pk).update(filters=_depends_on(dependency.id))
        FeatureFlag.objects.filter(pk=dependent.pk).update(filters=_depends_on(middle.id))
        holding, release = threading.Event(), threading.Event()

        def hold_the_locks() -> None:
            try:
                with transaction.atomic():
                    lock_flag_for_write(middle.pk)
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        holder = threading.Thread(target=hold_the_locks)
        holder.start()
        assert holding.wait(timeout=30)
        try:
            for flag in (dependency, middle, dependent):
                with self.assertRaises(OperationalError), transaction.atomic():
                    FeatureFlag.objects.select_for_update(nowait=True).get(pk=flag.pk)
        finally:
            release.set()
            holder.join(timeout=30)

    def test_adding_a_dependency_waits_for_a_concurrent_runtime_change_to_it(self) -> None:
        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "client")
        dependent = self._flag("dependent", "client")
        body = {"filters": _depends_on(dependency.id)}
        serializer = FeatureFlagSerializer(
            instance=FeatureFlag.objects.get(pk=dependent.pk),
            data=body,
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data=body, method="PATCH", META={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        holding, release = threading.Event(), threading.Event()
        outcome: dict = {}

        def change_the_dependency_runtime() -> None:
            try:
                with transaction.atomic():
                    FeatureFlag.objects.select_for_update().get(pk=dependency.pk)
                    FeatureFlag.objects.filter(pk=dependency.pk).update(evaluation_runtime="server", version=2)
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        def add_the_dependency() -> None:
            try:
                # The dependency still reads as client-side here, because the runtime change has not committed.
                assert serializer.is_valid(), serializer.errors
                serializer.save()
                outcome["saved"] = True
            except ValidationError as error:
                outcome["error"] = error
            finally:
                connection.close()

        changer = threading.Thread(target=change_the_dependency_runtime)
        writer = threading.Thread(target=add_the_dependency)
        changer.start()
        assert holding.wait(timeout=30)
        writer.start()
        blocked = self._waits_on_a_lock(writer)
        release.set()
        changer.join(timeout=30)
        writer.join(timeout=30)

        assert blocked, "the write did not wait for the runtime change to commit"
        assert "error" in outcome, outcome
        assert "client-side only" in str(outcome["error"]) or "server-side only" in str(outcome["error"])
        assert FeatureFlag.objects.get(pk=dependent.pk).filters != body["filters"]

    def test_a_runtime_change_waits_for_a_concurrent_write_that_adds_a_dependent(self) -> None:
        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "client")
        dependent = self._flag("dependent", "client")
        body = {"evaluation_runtime": "server"}
        serializer = FeatureFlagSerializer(
            instance=FeatureFlag.objects.get(pk=dependency.pk),
            data=body,
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data=body, method="PATCH", META={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        holding, release = threading.Event(), threading.Event()
        outcome: dict = {}

        def add_the_dependent() -> None:
            try:
                with transaction.atomic():
                    list(
                        FeatureFlag.objects.select_for_update(of=("self",))
                        .filter(pk__in=[dependent.pk, dependency.pk])
                        .order_by("id")
                    )
                    FeatureFlag.objects.filter(pk=dependent.pk).update(filters=_depends_on(dependency.id))
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        def change_the_runtime() -> None:
            try:
                # The dependent is not committed yet, so the dependency looks free to change.
                assert serializer.is_valid(), serializer.errors
                serializer.save()
                outcome["saved"] = True
            except ValidationError as error:
                outcome["error"] = error
            finally:
                connection.close()

        adder = threading.Thread(target=add_the_dependent)
        changer = threading.Thread(target=change_the_runtime)
        adder.start()
        assert holding.wait(timeout=30)
        changer.start()
        blocked = self._waits_on_a_lock(changer)
        release.set()
        adder.join(timeout=30)
        changer.join(timeout=30)

        assert blocked, "the runtime change did not wait for the write to commit"
        assert "error" in outcome, outcome
        assert FeatureFlag.objects.get(pk=dependency.pk).evaluation_runtime == "client"

    def test_a_runtime_change_waits_for_a_concurrent_runtime_change_to_a_stored_dependency(self) -> None:
        from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer

        dependency = self._flag("dependency", "all")
        flag = self._flag("flag", "client")
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=_depends_on(dependency.id))
        body = {"evaluation_runtime": "server"}
        serializer = FeatureFlagSerializer(
            instance=FeatureFlag.objects.get(pk=flag.pk),
            data=body,
            partial=True,
            context={
                "request": SimpleNamespace(user=self.user, data=body, method="PATCH", META={}),
                "team": self.team,
                "team_id": self.team.id,
                "project_id": self.team.project_id,
                "get_team": lambda: self.team,
            },
        )
        holding, release = threading.Event(), threading.Event()
        outcome: dict = {}

        def make_the_dependency_client_side() -> None:
            try:
                with transaction.atomic():
                    FeatureFlag.objects.select_for_update().get(pk=dependency.pk)
                    FeatureFlag.objects.filter(pk=dependency.pk).update(evaluation_runtime="client", version=2)
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        def change_the_runtime() -> None:
            try:
                assert serializer.is_valid(), serializer.errors
                serializer.save()
                outcome["saved"] = True
            except ValidationError as error:
                outcome["error"] = error
            finally:
                connection.close()

        holder = threading.Thread(target=make_the_dependency_client_side)
        writer = threading.Thread(target=change_the_runtime)
        holder.start()
        assert holding.wait(timeout=30)
        writer.start()
        blocked = self._waits_on_a_lock(writer)
        release.set()
        holder.join(timeout=30)
        writer.join(timeout=30)

        assert blocked, "the runtime change did not wait for the lock on its stored dependency"
        assert "error" in outcome, outcome
        assert FeatureFlag.objects.get(pk=flag.pk).evaluation_runtime == "client"
