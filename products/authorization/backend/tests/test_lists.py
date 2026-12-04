import itertools
from typing import cast
from uuid import UUID

import pytest
from posthog.test.base import BaseTest
from unittest.mock import PropertyMock, patch

from django.apps import apps
from django.db.models import Model

from parameterized import parameterized

from posthog.auth import ProjectSecretAPIKeyUser
from posthog.constants import AvailableFeature
from posthog.models import Element, ElementGroup, Organization, OrganizationMembership, Team, User
from posthog.models.file_system.file_system import FileSystem
from posthog.synthetic_user import SyntheticUser
from posthog.test.api_keys import create_project_secret_api_key
from posthog.user_permissions import UserPermissions

from products.access_control.backend.facade.testing import add_role_member, create_access_control, create_role
from products.access_control.backend.facade.user_access_control import (
    UserAccessControl,
    model_to_resource,
    visible_teams_for_user,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import ObjectIds, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.logic import session
from products.authorization.backend.presentation.querysets import (
    _project_team_ids,
    can_filter_queryset,
    filter_file_system_queryset,
    filter_projects,
    filter_queryset,
    filter_visible_projects,
)
from products.cdp.backend.models.plugin import Plugin
from products.dashboards.backend.models.dashboard import Dashboard
from products.session_replay.backend.models.session_recording import SessionRecording
from products.warehouse_sources.backend.facade.api import denied_table_ids
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

OBJECT_SCENARIOS = [
    "no_rules",
    "resource_none",
    "object_none",
    "member_viewer_on_object_with_resource_none",
    "role_viewer_on_object_with_resource_none",
    "creator_with_object_none",
    "org_admin_with_object_none",
    "feature_off_with_object_none",
]

# Rules on warehouse tables and their sources. Each scenario also carries the same rules on single tables.
TABLE_SCENARIOS = [
    "no_rules",
    "source_member_none",
    "source_default_none",
    "source_default_viewer_with_source_type_none",
    "source_type_none",
    "source_type_none_with_member_viewer_on_source",
    "table_type_none",
    "table_type_viewer_with_source_type_none",
    "org_admin_with_source_member_none",
    "org_admin_include_all_with_source_member_none",
    "feature_off_with_source_member_none",
]

SUBJECTS = ["member", "request_user", "former_member", "service_principal"]


class TestListsMatchCurrentRules(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self._set_access_control_feature(True)
        self.other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "testtest")
        self.shared = Dashboard.objects.create(team=self.team, name="Shared", created_by=self.other_user)
        self.restricted = Dashboard.objects.create(team=self.team, name="Restricted", created_by=self.other_user)
        self.own = Dashboard.objects.create(team=self.team, name="Own", created_by=self.user)

    def _set_access_control_feature(self, enabled: bool) -> None:
        features = [AvailableFeature.ACCESS_CONTROL, AvailableFeature.ROLE_BASED_ACCESS] if enabled else []
        self.organization.available_product_features = [{"key": feature, "name": feature} for feature in features]
        self.organization.save()

    def _rule(
        self,
        resource: str,
        level: str,
        resource_id: str | None = None,
        *,
        member: bool = False,
        role_id: UUID | None = None,
        team: Team | None = None,
    ) -> None:
        create_access_control(
            team_id=(team or self.team).id,
            resource=resource,
            access_level=level,
            resource_id=resource_id,
            organization_member_id=self.organization_membership.id if member else None,
            role_id=role_id,
        )

    def _make_org_admin(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _set_up(self, scenario: str) -> None:
        restricted_id = str(self.restricted.id)
        if scenario == "resource_none":
            self._rule("dashboard", "none")
        elif scenario in ("object_none", "creator_with_object_none", "org_admin_with_object_none"):
            self._rule("dashboard", "none", restricted_id)
        elif scenario == "member_viewer_on_object_with_resource_none":
            self._rule("dashboard", "none")
            self._rule("dashboard", "viewer", restricted_id, member=True)
        elif scenario == "role_viewer_on_object_with_resource_none":
            role_id = create_role(organization_id=self.organization.id, name="Finance")
            add_role_member(role_id=role_id, user_id=self.user.id)
            self._rule("dashboard", "none")
            self._rule("dashboard", "viewer", restricted_id, role_id=role_id)
        elif scenario == "feature_off_with_object_none":
            self._rule("dashboard", "none", restricted_id)
            self._set_access_control_feature(False)
        if scenario == "creator_with_object_none":
            self.restricted.created_by = self.user
            self.restricted.save()
        if scenario == "org_admin_with_object_none":
            self._make_org_admin()

    @parameterized.expand(
        [
            (
                f"{scenario}_{action.value}_{'most_specific' if most_specific else 'legacy'}_{subject}",
                scenario,
                action,
                most_specific,
                subject,
            )
            for scenario, action, most_specific, subject in itertools.product(
                OBJECT_SCENARIOS, [Action.VIEW, Action.QUERY], [True, False], SUBJECTS
            )
        ]
    )
    def test_list_objects_matches_v1_list_filter(
        self, _name: str, scenario: str, action: Action, most_specific: bool, subject: str
    ) -> None:
        Organization.objects.filter(pk=self.organization.pk).update(uses_most_specific_access_resolution=most_specific)
        self.organization.refresh_from_db()
        self._set_up(scenario)
        former_member = User.objects.create_and_join(
            Organization.objects.create(name="Other"), "former@posthog.com", "x"
        )
        Dashboard.objects.create(team=self.team, name="Former member's", created_by=former_member)
        dashboards = Dashboard.objects.filter(team=self.team)

        result = self._list_dashboards(subject, action, former_member)

        if subject in ("former_member", "service_principal"):
            expected = set()
        else:
            # QUERY follows the query guard, which gives an org admin every object, as the list filter's admin flag does.
            expected = set(
                UserAccessControl(self.user, self.team)
                .filter_queryset_by_access_level(dashboards, include_all_if_admin=action == Action.QUERY)
                .values_list("id", flat=True)
            )
        listed = {
            dashboard.id
            for dashboard in dashboards
            if result.allows(str(dashboard.id), created_by_user_id=dashboard.created_by_id)
        }
        assert listed == expected

    def _list_dashboards(self, subject: str, action: Action, former_member: User) -> ObjectIds:
        resource = Resource(type=ResourceType.DASHBOARD, project_id=self.team.id)
        if subject in ("member", "former_member"):
            user = self.user if subject == "member" else former_member
            return authorization.list_objects(
                resource=resource, action=action, subject=Subject(user_id=user.id), creator_exempt=True
            )
        principal = self.user if subject == "request_user" else SyntheticUser(self.team, "service")
        with session.scope(lambda: principal):
            return authorization.list_objects(resource=resource, action=action, creator_exempt=True)

    @parameterized.expand(
        [
            (f"{setup}_{model.__name__}", model, ids, admin, include_all_if_admin, resource_none)
            for (setup, admin, include_all_if_admin, resource_none), (model, ids) in itertools.product(
                [
                    ("member", False, False, False),
                    ("member_without_resource_access", False, False, True),
                    ("org_admin", True, False, False),
                    ("org_admin_include_all", True, True, False),
                ],
                # A model without `created_by` gets no creator condition.
                [(Dashboard, ("1", "2")), (SessionRecording, (str(UUID(int=1)), str(UUID(int=2))))],
            )
        ]
    )
    def test_filter_queryset_runs_the_v1_filter(
        self,
        _name: str,
        model: type[Model],
        ids: tuple[str, str],
        admin: bool,
        include_all_if_admin: bool,
        resource_none: bool,
    ) -> None:
        resource = model_to_resource(model)
        assert resource is not None
        if resource_none:
            self._rule(resource, "none")
            self._rule(resource, "viewer", ids[0], member=True)
        else:
            self._rule(resource, "none", ids[1])
        if admin:
            self._make_org_admin()
        rows = model._default_manager.filter(team=self.team)

        filtered = filter_queryset(
            rows,
            resource=Resource(type=ResourceType(resource), project_id=self.team.id),
            subject=Subject(user_id=self.user.id),
            include_all_if_admin=include_all_if_admin,
        )

        expected = UserAccessControl(self.user, self.team).filter_queryset_by_access_level(
            rows.filter(team_id__in=_project_team_ids(self.team.id)), include_all_if_admin=include_all_if_admin
        )
        assert str(filtered.query) == str(expected.query)

    @parameterized.expand(
        [
            (f"{scenario}_{'most_specific' if most_specific else 'legacy'}", scenario, most_specific)
            for scenario, most_specific in itertools.product(TABLE_SCENARIOS, [True, False])
        ]
    )
    def test_filter_queryset_hides_tables_as_the_table_list_does(
        self, _name: str, scenario: str, most_specific: bool
    ) -> None:
        Organization.objects.filter(pk=self.organization.pk).update(uses_most_specific_access_resolution=most_specific)
        self.organization.refresh_from_db()
        ruled, plain = (
            ExternalDataSource.objects.create(
                team=self.team, source_id=name, connection_id=name, status="Completed", source_type="Postgres"
            )
            for name in ("ruled", "plain")
        )

        def table(name: str, source: ExternalDataSource | None, created_by: User | None = None) -> DataWarehouseTable:
            return DataWarehouseTable.objects.create(
                team=self.team, name=name, format="Parquet", external_data_source=source, created_by=created_by
            )

        table("under_ruled", ruled)
        table("under_plain", plain)
        table("without_source", None)
        table("own", ruled, created_by=self.user)
        for name, level, member in [("granted", "viewer", True), ("denied", "none", True), ("shared", "viewer", False)]:
            self._rule("warehouse_table", level, str(table(name, ruled).id), member=member)

        source_id = str(ruled.id)
        if scenario.endswith("source_member_none"):
            self._rule("external_data_source", "none", source_id, member=True)
        elif scenario == "source_default_none":
            self._rule("external_data_source", "none", source_id)
        elif scenario == "source_default_viewer_with_source_type_none":
            self._rule("external_data_source", "none")
            self._rule("external_data_source", "viewer", source_id)
        elif scenario == "source_type_none":
            self._rule("external_data_source", "none")
        elif scenario == "source_type_none_with_member_viewer_on_source":
            self._rule("external_data_source", "none")
            self._rule("external_data_source", "viewer", source_id, member=True)
        elif scenario == "table_type_none":
            self._rule("warehouse_objects", "none")
        elif scenario == "table_type_viewer_with_source_type_none":
            self._rule("warehouse_objects", "viewer")
            self._rule("external_data_source", "none")
        if scenario.startswith("org_admin"):
            self._make_org_admin()
        if scenario.startswith("feature_off"):
            self._set_access_control_feature(False)
        include_all_if_admin = scenario.startswith("org_admin_include_all")
        tables = DataWarehouseTable.objects.filter(team=self.team)

        filtered = filter_queryset(
            tables,
            resource=Resource(type=ResourceType.WAREHOUSE_TABLE, project_id=self.team.id),
            subject=Subject(user_id=self.user.id),
            include_all_if_admin=include_all_if_admin,
        )

        # The table list: the list filter on the tables' own rules, then every table its source denies.
        access = UserAccessControl(self.user, self.team)
        expected = access.filter_queryset_by_access_level(tables, include_all_if_admin=include_all_if_admin)
        if access.has_resource_access("warehouse_table"):
            expected = expected.exclude(id__in=denied_table_ids(self.team.id, access))
        assert {table.name for table in filtered} == {table.name for table in expected}

        # One-object callers, such as the HogQL adapter, read the same result through `allows`.
        result = authorization.list_objects(
            resource=Resource(type=ResourceType.WAREHOUSE_TABLE, project_id=self.team.id),
            action=Action.QUERY if include_all_if_admin else Action.VIEW,
            subject=Subject(user_id=self.user.id),
            creator_exempt=True,
        )
        allowed = {
            table.name for table in tables if result.allows(str(table.id), created_by_user_id=table.created_by_id)
        }
        assert allowed == {table.name for table in expected}

    @parameterized.expand(
        [
            ("project_scoped", Dashboard, True),
            ("falls_back_to_a_parent", DataWarehouseTable, True),
            ("project", Team, False),
            ("organization", Organization, False),
            ("no_team", Plugin, False),
            ("team_through_one_of_two_relations", Element, False),
        ]
    )
    def test_can_filter_queryset(self, _name: str, model: type[Model], expected: bool) -> None:
        assert can_filter_queryset(model) is expected

    def test_filter_queryset_keeps_only_rows_of_the_project(self) -> None:
        environment = Team.objects.create(organization=self.organization, project=self.team.project, name="Env")
        elsewhere = Team.objects.create(organization=self.organization, name="Elsewhere")
        Dashboard.objects.create(team=environment, name="Environment's", created_by=self.other_user)
        Dashboard.objects.create(team=elsewhere, name="Elsewhere's", created_by=self.other_user)
        dashboard_resource = Resource(type=ResourceType.DASHBOARD, project_id=self.team.id)

        dashboards = filter_queryset(
            Dashboard.objects.all(), resource=dashboard_resource, subject=Subject(user_id=self.user.id)
        )

        assert set(dashboards.values_list("name", flat=True)) == {"Shared", "Restricted", "Own", "Environment's"}
        for team in (self.team, elsewhere):
            ElementGroup.objects.create(team=team, elements=[Element(tag_name=team.name)])
        elements = filter_queryset(
            Element.objects.all(),
            resource=Resource(type=ResourceType.ELEMENT, project_id=self.team.id),
            subject=Subject(user_id=self.user.id),
            team_lookup="group__team_id",
        )
        assert list(elements.values_list("tag_name", flat=True)) == [self.team.name]
        with pytest.raises(ValueError):
            filter_queryset(Element.objects.all(), resource=dashboard_resource, subject=Subject(user_id=self.user.id))

    @parameterized.expand(
        [
            ("read_scope", ["dashboard:read"], True, True),
            ("write_scope", ["dashboard:write"], True, True),
            ("other_scope", ["insight:read"], True, False),
            ("key_of_another_project", ["dashboard:read"], False, False),
        ]
    )
    def test_project_secret_key_lists_every_row_its_scope_reads(
        self, _name: str, scopes: list[str], own_project: bool, everything: bool
    ) -> None:
        self._rule("dashboard", "none", str(self.restricted.id))
        team = self.team if own_project else Team.objects.create(organization=self.organization, name="Other")
        key, _ = create_project_secret_api_key(team, scopes=scopes)

        with session.scope(lambda: ProjectSecretAPIKeyUser(key)):
            result = authorization.list_objects(
                resource=Resource(type=ResourceType.DASHBOARD, project_id=self.team.id), action=Action.VIEW
            )

        assert result == (
            ObjectIds(ids=frozenset(), complete=True, excluded=True)
            if everything
            else ObjectIds(ids=frozenset(), complete=True)
        )

    def test_list_objects_lists_every_model_that_can_filter_queryset_reports(self) -> None:
        for model in apps.get_models():
            if not can_filter_queryset(model):
                continue
            with self.subTest(model=model.__name__):
                authorization.list_objects(
                    resource=Resource(type=ResourceType(cast(str, model_to_resource(model))), project_id=self.team.id),
                    action=Action.VIEW,
                    subject=Subject(user_id=self.user.id),
                )

    def test_filter_file_system_queryset_runs_the_v1_filter(self) -> None:
        self._rule("dashboard", "none", str(self.restricted.id))
        entries = FileSystem.objects.filter(team=self.team)
        denied_refs = {("dashboard", self.team.id): [str(self.own.id)]}

        filtered = filter_file_system_queryset(
            entries, project_id=self.team.id, subject=Subject(user_id=self.user.id), extra_denied_refs=denied_refs
        )

        expected = UserAccessControl(self.user, self.team).filter_and_annotate_file_system_queryset(
            entries, denied_refs
        )
        assert str(filtered.query) == str(expected.query)

    def test_filter_file_system_queryset_shows_a_non_member_nothing(self) -> None:
        outsider = User.objects.create_and_join(Organization.objects.create(name="Other"), "outsider@posthog.com", "x")
        FileSystem.objects.create(
            team=self.team, path="Shared", type="dashboard", ref=str(self.shared.id), created_by=self.other_user
        )
        entries = FileSystem.objects.filter(team=self.team)

        filtered = filter_file_system_queryset(entries, project_id=self.team.id, subject=Subject(user_id=outsider.id))

        assert entries.exists()
        assert not filtered.exists()

    @parameterized.expand(
        [
            ("member", False, False, False, False),
            ("private_project", True, False, False, False),
            ("org_admin", True, True, False, False),
            ("member_of_another_organization", True, False, True, False),
            ("effective_org_admin", True, False, False, True),
        ]
    )
    def test_project_list_matches_visible_teams(
        self, _name: str, private: bool, admin: bool, member_elsewhere: bool, effective_admin: bool
    ) -> None:
        private_team = Team.objects.create(organization=self.organization, name="Private")
        elsewhere = Organization.objects.create(name="Elsewhere")
        Team.objects.create(organization=elsewhere, name="Foreign")
        if member_elsewhere:
            self.user.join(organization=elsewhere)
        if private:
            self._rule("project", "none", str(private_team.id), team=private_team)
        if admin:
            self._make_org_admin()
        if effective_admin:
            self.enterContext(
                patch.object(
                    OrganizationMembership,
                    "effective_level",
                    new_callable=PropertyMock,
                    return_value=OrganizationMembership.Level.ADMIN,
                )
            )

        result = authorization.list_objects(
            resource=Resource(type=ResourceType.PROJECT, organization_id=self.organization.id),
            action=Action.VIEW,
            subject=Subject(user_id=self.user.id),
        )

        expected = visible_teams_for_user(
            self.organization,
            UserAccessControl(user=self.user, organization_id=str(self.organization.id)),
            UserPermissions(self.user),
        )
        assert not result.excluded
        assert result.ids == {str(team_id) for team_id in expected.values_list("id", flat=True)}
        if admin or effective_admin:
            assert str(private_team.id) in result.ids
        projects = filter_projects(
            Team.objects.filter(organization=self.organization),
            organization_id=self.organization.id,
            subject=Subject(user_id=self.user.id),
        )
        assert set(projects.values_list("id", flat=True)) == set(expected.values_list("id", flat=True))

        second = Organization.objects.create(name="Second")
        OrganizationMembership.objects.create(user=self.user, organization=second)
        Team.objects.create(organization=second, name="Second")
        visible = filter_visible_projects(Team.objects.all(), subject=Subject(user_id=self.user.id))
        assert set(visible.values_list("id", flat=True)) == set(UserPermissions(self.user).team_ids_visible_for_user)

    def test_list_over_the_limit_allows_nothing(self) -> None:
        self._rule("dashboard", "none")
        self._rule("dashboard", "viewer", str(self.shared.id), member=True)
        self._rule("dashboard", "viewer", str(self.restricted.id), member=True)

        result = authorization.list_objects(
            resource=Resource(type=ResourceType.DASHBOARD, project_id=self.team.id),
            action=Action.VIEW,
            subject=Subject(user_id=self.user.id),
            limit=1,
        )

        assert not result.complete
        assert not result.allows(str(self.shared.id))

    @parameterized.expand(
        [
            ("edit", Resource(type=ResourceType.DASHBOARD, project_id=1), Action.EDIT, NotImplementedError),
            ("one_object", Resource(type=ResourceType.DASHBOARD, id="1", project_id=1), Action.VIEW, ValueError),
            ("no_project", Resource(type=ResourceType.DASHBOARD), Action.VIEW, ValueError),
            ("organizations", Resource(type=ResourceType.ORGANIZATION), Action.VIEW, ValueError),
            ("project_query", Resource(type=ResourceType.PROJECT), Action.QUERY, NotImplementedError),
            (
                "view_property_values",
                Resource(type=ResourceType.PROPERTY_VALUES, project_id=1),
                Action.VIEW,
                ValueError,
            ),
            (
                "one_property_value",
                Resource(type=ResourceType.PROPERTY_VALUES, project_id=1, id="1"),
                Action.QUERY,
                ValueError,
            ),
        ]
    )
    def test_list_rejects_what_the_current_rules_cannot_list(
        self, _name: str, resource: Resource, action: Action, error: type[Exception]
    ) -> None:
        with pytest.raises(error):
            authorization.list_objects(resource=resource, action=action, subject=Subject(user_id=self.user.id))
