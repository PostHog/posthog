from datetime import UTC, datetime, timedelta

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.api.test.test_log_entries import create_log_entry
from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.models.role import Role, RoleMembership
from products.cdp.backend.hidden_properties import FEATURE_FLAG, WORKER_RELOAD_MARGIN
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cdp.backend.models.plugin import Plugin, PluginConfig, PluginSourceFile
from products.event_definitions.backend.models import PropertyDefinition


def stripping_flag(*results: bool | Exception):
    """Answer the stripping flag with `results` in turn, repeating the last, and every other flag as off."""
    remaining = list(results)

    def feature_enabled(key: str, *_args: object, **_kwargs: object) -> bool:
        if key != FEATURE_FLAG:
            return False
        result = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(result, Exception):
            raise result
        return result

    return patch("products.cdp.backend.hidden_properties.posthoganalytics.feature_enabled", side_effect=feature_enabled)


class PropertyAccessTestBase(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": feature, "name": feature}
            for feature in [
                AvailableFeature.PROPERTY_ACCESS_CONTROL,
                AvailableFeature.ROLE_BASED_ACCESS,
                AvailableFeature.DATA_PIPELINES,
            ]
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        self.property = PropertyDefinition.objects.create(
            team=self.team, name="private_note", type=PropertyDefinition.Type.EVENT
        )
        self.rule = PropertyAccessControl.objects.create(
            team=self.team, property_definition=self.property, access_level="none"
        )
        for worker_reload in (
            "products.cdp.backend.models.hog_functions.hog_function.reload_hog_functions_on_workers",
            "products.cdp.backend.models.plugin.reload_plugins_on_workers",
        ):
            reload_workers = patch(worker_reload)
            reload_workers.start()
            self.addCleanup(reload_workers.stop)
        self.url = f"/api/projects/{self.team.pk}/hog_functions/"


class TestCDPPropertyAccess(PropertyAccessTestBase):
    def _create_source_plugin(self, capabilities: dict[str, list[str]] | None = None) -> Plugin:
        self.organization.plugins_access_level = Organization.PluginsAccessLevel.ROOT
        self.organization.save()
        plugin = Plugin.objects.create(
            organization=self.organization, name="Test plugin", config_schema=[], capabilities=capabilities or {}
        )
        PluginConfig.objects.create(team=self.team, plugin=plugin, config={}, enabled=True, order=0)
        PluginSourceFile.objects.create(plugin=plugin, filename="index.ts", source="'original'")
        return plugin

    @parameterized.expand(
        [
            ("destination", PropertyDefinition.Type.EVENT),
            ("destination", PropertyDefinition.Type.PERSON),
            ("transformation", PropertyDefinition.Type.EVENT),
        ]
    )
    def test_restricted_member_cannot_create_function(self, function_type: str, property_type: int) -> None:
        self.property.type = property_type
        self.property.save()

        response = self.client.post(
            self.url,
            {"name": "Test pipeline", "type": function_type, "hog": "print(event.properties.private_note);"},
        )

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()
        assert not HogFunction.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("patch", ""),
            ("post", "/invocations"),
            ("post", "/rerun"),
            ("post", "/publish"),
            ("post", "/discard_draft"),
            ("post", "/revisions/1/restore"),
            ("get", "/logs"),
        ]
    )
    def test_restricted_member_cannot_execute_or_change_existing_function(self, method: str, suffix: str) -> None:
        function = HogFunction.objects.create(team=self.team, name="Existing pipeline", hog="return null")

        response = getattr(self.client, method)(f"{self.url}{function.pk}{suffix}/", {"name": "Changed pipeline"})

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()
        function.refresh_from_db()
        assert function.name == "Existing pipeline"

    def test_restricted_member_cannot_reorder_transformations(self) -> None:
        response = self.client.patch(f"{self.url}rearrange/", {"order": []})

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()

    @parameterized.expand([("default",), ("member",), ("role",)])
    def test_effective_property_permissions_are_used(self, rule_scope: str) -> None:
        if rule_scope == "member":
            self.rule.organization_member = self.organization_membership
        elif rule_scope == "role":
            role = Role.objects.create(organization=self.organization, name="Restricted member")
            RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
            self.rule.role = role
        self.rule.save()

        denied = self.client.post(self.url, {"name": "Test pipeline", "hog": "return null"})
        assert denied.status_code == 403, denied.json()

        self.rule.access_level = "read"
        self.rule.save()
        allowed = self.client.post(self.url, {"name": "Test pipeline", "hog": "return null"})
        assert allowed.status_code == 201, allowed.json()

    def test_member_read_override_allows_configuration(self) -> None:
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.property,
            organization_member=self.organization_membership,
            access_level="read",
        )

        response = self.client.post(self.url, {"name": "Test pipeline", "hog": "return null"})

        assert response.status_code == 201, response.json()

    def test_admin_can_configure_functions(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        response = self.client.post(self.url, {"name": "Test pipeline", "hog": "return null"})

        assert response.status_code == 201, response.json()

    def test_api_key_cannot_bypass_property_permissions(self) -> None:
        key = self.create_personal_api_key_with_scopes(["hog_function:write"])
        self.client.logout()

        response = self.client.post(
            self.url,
            {"name": "Test pipeline", "hog": "return null"},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()

    def test_restrictions_in_another_project_do_not_block_configuration(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")

        response = self.client.post(
            f"/api/projects/{other_team.pk}/hog_functions/", {"name": "Test pipeline", "hog": "return null"}
        )

        assert response.status_code == 201, response.json()

    def test_rules_are_inactive_without_property_access_control(self) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.post(self.url, {"name": "Test pipeline", "hog": "return null"})

        assert response.status_code == 201, response.json()

    def test_restricted_member_can_read_configuration(self) -> None:
        function = HogFunction.objects.create(team=self.team, name="Existing pipeline", hog="return null")

        assert self.client.get(self.url).status_code == 200
        response = self.client.get(f"{self.url}{function.pk}/")
        assert response.status_code == 200, response.json()
        assert response.json()["name"] == "Existing pipeline"

    def test_restricted_member_cannot_create_zapier_hook(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/hooks/",
            {"event": "action_performed", "target": "https://hooks.zapier.com/hooks/standard/123/example"},
        )

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()

    @parameterized.expand(
        [("plugin_configs",), ("pipeline_destination_configs",), ("pipeline_transformation_configs",)]
    )
    def test_restricted_member_cannot_edit_legacy_configuration(self, route: str) -> None:
        plugin = Plugin.objects.create(organization=self.organization, name="Test plugin", config_schema=[])
        config = PluginConfig.objects.create(team=self.team, plugin=plugin, config={}, enabled=False, order=0)

        response = self.client.patch(f"/api/projects/{self.team.pk}/{route}/{config.pk}/", {"enabled": True})

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()
        config.refresh_from_db()
        assert not config.enabled

    def test_restricted_member_cannot_read_legacy_plugin_logs(self) -> None:
        plugin = Plugin.objects.create(organization=self.organization, name="Test plugin", config_schema=[])
        config = PluginConfig.objects.create(team=self.team, plugin=plugin, config={}, enabled=False, order=0)

        response = self.client.get(f"/api/projects/{self.team.pk}/plugin_configs/{config.pk}/logs/")

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()

    def test_restricted_member_cannot_check_plugin_for_updates(self) -> None:
        plugin = self._create_source_plugin()

        response = self.client.get(f"/api/organizations/{self.organization.pk}/plugins/{plugin.pk}/check_for_updates/")

        assert response.status_code == 403, response.json()
        plugin.refresh_from_db()
        assert plugin.latest_tag_checked_at is None

    @parameterized.expand(
        [
            ("plugins", {}),
            ("pipeline_transformations", {"methods": ["processEvent"]}),
            ("pipeline_destinations", {"methods": ["onEvent"]}),
            ("pipeline_frontend_apps", {}),
            ("pipeline_import_apps", {"scheduled_tasks": ["runEveryMinute"]}),
        ]
    )
    def test_restricted_member_cannot_update_plugin_source(
        self, route: str, capabilities: dict[str, list[str]]
    ) -> None:
        plugin = self._create_source_plugin(capabilities)
        url = f"/api/organizations/{self.organization.pk}/{route}/{plugin.pk}/"

        assert self.client.get(f"{url}source/").json() == {"index.ts": "'original'"}
        response = self.client.patch(f"{url}update_source/", {"index.ts": "'updated'"})

        assert response.status_code == 403, response.json()
        assert "property access" in response.json()["detail"].lower()
        assert PluginSourceFile.objects.get(plugin=plugin, filename="index.ts").source == "'original'"

    @parameterized.expand([("member_override",), ("role_override",), ("admin",), ("feature_disabled",)])
    def test_allowed_member_can_update_plugin_source(self, access: str) -> None:
        plugin = self._create_source_plugin()
        if access == "member_override":
            PropertyAccessControl.objects.create(
                team=self.team,
                property_definition=self.property,
                organization_member=self.organization_membership,
                access_level="read",
            )
        elif access == "role_override":
            role = Role.objects.create(organization=self.organization, name="Readers")
            RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
            PropertyAccessControl.objects.create(
                team=self.team, property_definition=self.property, role=role, access_level="read"
            )
        elif access == "admin":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        else:
            self.organization.available_product_features = []
            self.organization.save()

        response = self.client.patch(
            f"/api/organizations/{self.organization.pk}/plugins/{plugin.pk}/update_source/",
            {"index.ts": "'updated'"},
        )

        assert response.status_code == 200, response.json()
        assert PluginSourceFile.objects.get(plugin=plugin, filename="index.ts").source == "'updated'"

    def test_plugin_edits_check_restrictions_outside_the_current_project(self) -> None:
        plugin = self._create_source_plugin()
        self.user.current_team = Team.objects.create(organization=self.organization, name="Other project")
        self.user.save()

        response = self.client.patch(
            f"/api/organizations/{self.organization.pk}/plugins/{plugin.pk}/update_source/",
            {"index.ts": "'updated'"},
        )

        assert response.status_code == 403, response.json()
        assert PluginSourceFile.objects.get(plugin=plugin, filename="index.ts").source == "'original'"

    def test_plugin_edits_ignore_restrictions_in_other_organizations(self) -> None:
        plugin = self._create_source_plugin()
        other_organization = Organization.objects.create(
            name="Other organization", available_product_features=self.organization.available_product_features
        )
        other_team = Team.objects.create(organization=other_organization, name="Other project")
        other_property = PropertyDefinition.objects.create(
            team=other_team, name="other_note", type=PropertyDefinition.Type.EVENT
        )
        self.rule.team = other_team
        self.rule.property_definition = other_property
        self.rule.save()

        response = self.client.patch(
            f"/api/organizations/{self.organization.pk}/plugins/{plugin.pk}/update_source/",
            {"index.ts": "'updated'"},
        )

        assert response.status_code == 200, response.json()
        assert PluginSourceFile.objects.get(plugin=plugin, filename="index.ts").source == "'updated'"

    @parameterized.expand([("admin",), ("member",)])
    def test_plugin_permission_queries_do_not_grow_with_projects(self, access: str) -> None:
        self.organization_membership.level = (
            OrganizationMembership.Level.ADMIN if access == "admin" else OrganizationMembership.Level.MEMBER
        )
        self.organization_membership.save()
        self.rule.access_level = "read"
        self.rule.save()

        def query_count() -> int:
            with CaptureQueriesContext(connection) as queries:
                assert not access_control_api.has_restricted_properties_in_organization(
                    user=self.user, organization_id=self.organization.id
                )
            return len(queries)

        baseline = query_count()
        for index in range(3):
            team = Team.objects.create(organization=self.organization, name=f"Project {index}")
            property_definition = PropertyDefinition.objects.create(
                team=team, name="public_note", type=PropertyDefinition.Type.EVENT
            )
            PropertyAccessControl.objects.create(
                team=team, property_definition=property_definition, access_level="read"
            )

        assert query_count() == baseline


class TestHiddenPropertyStripping(ClickhouseTestMixin, PropertyAccessTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.flag = stripping_flag(True)
        self.flag.start()
        self.addCleanup(self.flag.stop)
        # Hidden from another member only, so the restricted member can still see it.
        self.other_member = OrganizationMembership.objects.create(
            organization=self.organization,
            user=User.objects.create(email="other@example.com", distinct_id="other"),
            level=OrganizationMembership.Level.MEMBER,
        )
        self.visible_to_member = PropertyDefinition.objects.create(
            team=self.team, name="plan", type=PropertyDefinition.Type.PERSON
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.visible_to_member,
            organization_member=self.other_member,
            access_level="none",
        )

    def _destination(self, allowed: list[dict] | None) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name="Destination",
            type="destination",
            hog="return null",
            inputs_schema=[],
            inputs={},
            allowed_hidden_properties=allowed,
        )

    def test_restricted_member_creates_a_destination_without_the_properties_hidden_from_them(self) -> None:
        response = self.client.post(self.url, {"name": "Test pipeline", "type": "destination", "hog": "return null"})

        assert response.status_code == 201, response.json()
        expected = [{"name": "plan", "type": "person", "group_type_index": None}]
        assert response.json()["allowed_hidden_properties"] == expected
        assert HogFunction.objects.get(pk=response.json()["id"]).allowed_hidden_properties == expected

    @parameterized.expand([("admin",), ("granted",), ("unrestricted_project",)])
    def test_member_who_sees_every_property_creates_a_destination_that_receives_everything(self, access: str) -> None:
        if access == "admin":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        elif access == "granted":
            PropertyAccessControl.objects.create(
                team=self.team,
                property_definition=self.property,
                organization_member=self.organization_membership,
                access_level="read",
            )
        else:
            self.rule.delete()

        response = self.client.post(self.url, {"name": "Test pipeline", "type": "destination", "hog": "return null"})

        assert response.status_code == 201, response.json()
        assert response.json()["allowed_hidden_properties"] is None

    @parameterized.expand(
        [
            ("allows_a_property_hidden_from_them", [{"name": "private_note", "type": "event"}], 400),
            ("asks_for_every_property", None, 201),
            ("strips_everything", [], 201),
        ]
    )
    def test_restricted_member_choosing_what_a_new_destination_receives(
        self, _name: str, allowed: list[dict] | None, expected_status: int
    ) -> None:
        response = self.client.post(
            self.url,
            {
                "name": "Test pipeline",
                "type": "destination",
                "hog": "return null",
                "allowed_hidden_properties": allowed,
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == 201:
            # Asking for every property gets what they can see, the same as asking for nothing.
            assert response.json()["allowed_hidden_properties"] is not None

    @parameterized.expand([("transformation",), ("site_destination",), ("source_webhook",)])
    def test_restricted_member_still_cannot_create_types_that_are_not_stripped(self, function_type: str) -> None:
        response = self.client.post(self.url, {"name": "Test pipeline", "type": function_type, "hog": "return null"})

        assert response.status_code == 403, response.json()
        assert not HogFunction.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("patch", ""),
            ("post", "/invocations"),
            ("post", "/rerun"),
            ("get", "/logs"),
        ]
    )
    def test_restricted_member_cannot_use_a_destination_that_receives_properties_hidden_from_them(
        self, method: str, suffix: str
    ) -> None:
        for allowed in (None, [{"name": "private_note", "type": "event", "group_type_index": None}]):
            function = self._destination(allowed)

            response = getattr(self.client, method)(f"{self.url}{function.pk}{suffix}/", {"name": "Changed"})

            assert response.status_code == 403, response.json()
            function.refresh_from_db()
            assert function.name == "Destination"

    def test_restricted_member_edits_and_tests_a_destination_that_does_not_receive_hidden_properties(self) -> None:
        function = self._destination([])

        edited = self.client.patch(f"{self.url}{function.pk}/", {"name": "Changed"})
        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as invoke:
            invoke.return_value.status_code = 200
            invoke.return_value.json.return_value = {"status": "success", "logs": []}
            tested = self.client.post(
                f"{self.url}{function.pk}/invocations/", {"globals": {"event": {}}, "mock_async_functions": True}
            )

        assert edited.status_code == 200, edited.json()
        assert tested.status_code == 200, tested.json()
        assert invoke.call_args.kwargs["payload"]["configuration"]["allowed_hidden_properties"] == []

    @parameterized.expand(
        [
            ("receive_a_property_hidden_from_them", [{"name": "private_note", "type": "event"}]),
            ("receive_every_property", None),
        ]
    )
    def test_restricted_member_cannot_let_a_destination(self, _name: str, allowed: list[dict] | None) -> None:
        function = self._destination([])

        response = self.client.patch(f"{self.url}{function.pk}/", {"allowed_hidden_properties": allowed}, format="json")

        assert response.status_code == 400, response.json()
        function.refresh_from_db()
        assert function.allowed_hidden_properties == []

    @parameterized.expand(
        [("rearrange", "patch", "rearrange/"), ("enable_backfills", "post", "{id}/enable_backfills/")]
    )
    def test_restricted_member_cannot_run_team_wide_actions(self, _name: str, method: str, path: str) -> None:
        function = self._destination([])

        response = getattr(self.client, method)(f"{self.url}{path.format(id=function.pk)}", {"order": []})

        assert response.status_code == 403, response.json()

    @parameterized.expand(
        [
            ("allow_list_narrowed", ["log after reload"]),
            ("rule_hides_a_new_property", ["log after reload"]),
            # Nothing the destination received before is hidden now, so its logs stay readable.
            ("rule_for_a_property_already_hidden", ["log after reload", "log during reload", "older log"]),
            ("rule_removed", ["log after reload", "log during reload", "older log"]),
        ]
    )
    def test_restricted_member_only_reads_logs_written_after_hidden_properties_last_changed(
        self, change: str, expected: list[str]
    ) -> None:
        function = self._destination(None if change == "allow_list_narrowed" else [])
        create_log_entry(
            self.team.pk, "hog_function", str(function.pk), "older log", "INFO", timestamp="2026-01-01 00:00:00.000000"
        )
        if change == "allow_list_narrowed":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
            narrowed = self.client.patch(f"{self.url}{function.pk}/", {"allowed_hidden_properties": []}, format="json")
            assert narrowed.status_code == 200, narrowed.json()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
        elif change == "rule_hides_a_new_property":
            card = PropertyDefinition.objects.create(
                team=self.team, name="card_number", type=PropertyDefinition.Type.EVENT
            )
            PropertyAccessControl.objects.create(team=self.team, property_definition=card, access_level="none")
        elif change == "rule_for_a_property_already_hidden":
            PropertyAccessControl.objects.create(
                team=self.team, property_definition=self.visible_to_member, access_level="none"
            )
        else:
            PropertyAccessControl.objects.get(organization_member=self.other_member).delete()
        # The workers can still log what the old setting let through until they reload.
        during_reload = datetime.now(UTC) + WORKER_RELOAD_MARGIN - timedelta(minutes=1)
        after_reload = datetime.now(UTC) + WORKER_RELOAD_MARGIN + timedelta(minutes=1)
        for message, at in (("log during reload", during_reload), ("log after reload", after_reload)):
            create_log_entry(
                self.team.pk,
                "hog_function",
                str(function.pk),
                message,
                "INFO",
                timestamp=at.strftime("%Y-%m-%d %H:%M:%S.%f"),
            )

        restricted = self.client.get(f"{self.url}{function.pk}/logs/", {"after": "2025-01-01T00:00:00Z"})

        assert restricted.status_code == 200, restricted.json()
        assert [entry["message"] for entry in restricted.json()["results"]] == expected

    def test_restricted_member_reading_logs_keeps_the_default_lookback(self) -> None:
        function = self._destination([])
        HogFunction.objects.filter(pk=function.pk).update(
            hidden_properties_changed_at=datetime.now(UTC) - timedelta(days=60)
        )
        create_log_entry(
            self.team.pk,
            "hog_function",
            str(function.pk),
            "month old log",
            "INFO",
            timestamp=(datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S.%f"),
        )
        create_log_entry(self.team.pk, "hog_function", str(function.pk), "recent log", "INFO")

        response = self.client.get(f"{self.url}{function.pk}/logs/")

        assert response.status_code == 200, response.json()
        assert [entry["message"] for entry in response.json()["results"]] == ["recent log"]

    def test_with_the_flag_off_nothing_changes_what_a_destination_receives(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        function = self._destination([])

        with stripping_flag(False):
            response = self.client.patch(
                f"{self.url}{function.pk}/", {"allowed_hidden_properties": None}, format="json"
            )
            created = self.client.post(
                self.url, {"name": "New", "type": "destination", "hog": "return null"}, format="json"
            )

        assert response.status_code == 200, response.json()
        function.refresh_from_db()
        assert function.allowed_hidden_properties == []
        assert created.status_code == 201, created.json()
        assert created.json()["allowed_hidden_properties"] is None

    @parameterized.expand(
        [
            ("flag_off", [False]),
            ("flag_check_fails", [RuntimeError("flags unavailable")]),
            ("flag_turns_off_between_the_checks", [True, False]),
        ]
    )
    def test_restricted_member_is_blocked_while_stripping_is_off(
        self, _name: str, flag_results: list[bool | Exception]
    ) -> None:
        with stripping_flag(*flag_results):
            created = self.client.post(self.url, {"name": "New", "type": "destination", "hog": "return null"})
            info = self.client.get(f"{self.url}hidden_properties/")

        assert created.status_code == 403, created.json()
        assert not HogFunction.objects.filter(team=self.team).exists()
        assert info.json()["can_use_destinations"] is False

    def test_restricted_member_sees_which_properties_are_hidden(self) -> None:
        response = self.client.get(f"{self.url}hidden_properties/")

        assert response.status_code == 200, response.json()
        assert response.json() == {
            "hidden_properties": [
                {"name": "private_note", "type": "event", "group_type_index": None},
                {"name": "plan", "type": "person", "group_type_index": None},
            ],
            "hidden_from_you": [{"name": "private_note", "type": "event", "group_type_index": None}],
            "can_use_destinations": True,
        }
