import uuid
from datetime import timedelta

import pytest
from unittest.mock import AsyncMock, Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status
from temporalio.service import RPCError, RPCStatusCode

from posthog.models.organization import OrganizationMembership
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.cohorts.backend.models.cohort import Cohort
from products.data_modeling.backend.facade.api import mark_node_suspended, set_declared_target, suspension_state
from products.data_modeling.backend.facade.contracts import Bound, SavedQueryFrequencyBounds, TargetBounds
from products.data_modeling.backend.facade.models import DAG, DataWarehouseSavedQuery, Edge, Node, NodeType
from products.data_tools.backend.models.datawarehouse_saved_query_folder import DataWarehouseSavedQueryFolder
from products.data_warehouse.backend.presentation.views.saved_query.editing import DataWarehouseSavedQuerySerializer
from products.data_warehouse.backend.presentation.views.saved_query.sync_cadence import _frequency_bounds_payload
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.testing import WarehouseAccessControlTestMixin
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


@pytest.mark.ee
class TestDataWarehouseSavedQueryAccessControl(WarehouseAccessControlTestMixin):
    # Resource-level AC uses warehouse_table (views inherit from tables).
    # Object-level AC on a specific saved query still keys on "warehouse_view"
    # because model_to_resource(DataWarehouseSavedQuery) == "warehouse_view".
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="my_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )

    def _list_url(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/"

    def _detail_url(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.saved_query.id}/"

    @parameterized.expand(
        [
            # (access_level, method, expected_status, patch_body)
            ("viewer", "GET", status.HTTP_200_OK, None),
            ("viewer", "PATCH", status.HTTP_403_FORBIDDEN, {"name": "updated"}),
            ("viewer", "DELETE", status.HTTP_403_FORBIDDEN, None),
            ("editor", "GET", status.HTTP_200_OK, None),
            ("editor", "PATCH", status.HTTP_200_OK, {"name": "updated_name"}),
            ("none", "GET", status.HTTP_403_FORBIDDEN, None),
        ]
    )
    def test_access_level_matrix(self, access_level, method, expected_status, patch_body):
        user = (
            self.viewer_user
            if access_level == "viewer"
            else self.editor_user
            if access_level == "editor"
            else self.no_access_user
        )
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)

        if method == "GET":
            response = self.client.get(self._detail_url())
        elif method == "PATCH":
            response = self.client.patch(self._detail_url(), data=patch_body)
        elif method == "DELETE":
            response = self.client.delete(self._detail_url())
        else:
            raise AssertionError(f"Unsupported method {method}")

        self.assertEqual(response.status_code, expected_status)

    def test_viewer_can_list(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._list_url()).status_code, status.HTTP_200_OK)

    def test_project_default_none_blocks_non_creator_retrieve(self):
        self._create_project_default(access_level="none")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_creator_list_filters_to_own_queries_when_explicit_viewer(self):
        # Creator sees their own query; an object-level 'none' on another user's query excludes it.
        other_user = User.objects.create_and_join(self.organization, "otheruser@posthog.com", "testtest")
        other_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="other_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=other_user,
        )
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        # Object-level AC for saved queries uses "warehouse_view" (the model's own resource).
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(other_query.id),
            access_level="none",
            organization_member=membership,
        )
        self.client.force_login(self.user)
        response = self.client.get(self._list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [q["id"] for q in response.json()["results"]]
        self.assertIn(str(self.saved_query.id), ids)
        self.assertNotIn(str(other_query.id), ids)

    def test_non_creator_list_blocked_with_project_default_none(self):
        self._create_project_default(access_level="none")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._list_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_explicit_viewer_access_allows_list_with_project_default_none(self):
        self._create_project_default(access_level="none")
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._list_url()).status_code, status.HTTP_200_OK)

    def test_resume_schedules_skips_a_query_the_caller_cannot_edit(self):
        # Both queries are created by someone else, so the creator bypass cannot mask the deny.
        allowed = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="resume_allowed",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )
        denied = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="resume_denied",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )
        nodes = {}
        for label, saved_query in (("allowed", allowed), ("denied", denied)):
            node = Node.objects.create(
                team=self.team,
                dag=DAG.objects.create(team=self.team, name=f"resume_dag_{label}"),
                saved_query=saved_query,
                type=NodeType.MAT_VIEW,
            )
            mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid.uuid4()))
            node.save()
            nodes[label] = node

        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(denied.id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        response = self.client.post(
            f"/api/environments/{self.team.id}/warehouse_saved_queries/resume_schedules/",
            {"view_ids": [str(allowed.id), str(denied.id)]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        # The response must not reveal that the denied id names a real view.
        self.assertNotIn(str(denied.id), response.content.decode())
        nodes["allowed"].refresh_from_db()
        nodes["denied"].refresh_from_db()
        self.assertEqual(suspension_state(nodes["allowed"]), {})
        self.assertNotEqual(suspension_state(nodes["denied"]), {})

    def test_object_level_access_blocks_specific_query(self):
        # Grant viewer at resource level (warehouse_table), then deny object-level on this specific view.
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(
            self.viewer_user, resource="warehouse_view", resource_id=str(self.saved_query.id), access_level="none"
        )
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_user_access_level_field_is_present_in_response(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        response = self.client.get(self._detail_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json().get("user_access_level"), "viewer")

    def test_upsert_create_respects_object_level_none(self):
        # Regression: POST with an existing query's name performs an UPSERT-update.
        # Object-level access controls must still apply even though get_object() isn't called.
        self._create_access_control(self.editor_user, access_level="editor")  # resource-level editor
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(self.saved_query.id), access_level="none"
        )  # but object-level none for this specific view
        self.client.force_login(self.editor_user)
        response = self.client.post(
            self._list_url(),
            data={"name": self.saved_query.name, "query": {"kind": "HogQLQuery", "query": "select 2"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        # Confirm the query was NOT overwritten
        self.saved_query.refresh_from_db()
        self.assertEqual(self.saved_query.query, {"kind": "HogQLQuery", "query": "select 1"})

    @parameterized.expand(
        [
            ("allowed", "editor", "This name already refers to the model my_view. Choose a different name."),
            # Refused all the same, but without confirming a model the caller cannot read.
            ("denied", "none", "A table or view with this name already exists. Choose a different name."),
        ]
    )
    def test_a_models_name_is_refused_while_an_authored_model_answers_to_it(
        self, _case: str, object_access: str, detail: str
    ) -> None:
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user,
            resource="warehouse_view",
            resource_id=str(self.saved_query.id),
            access_level=object_access,
        )
        self.client.force_login(self.editor_user)

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda flag, *_args, **_kwargs: flag == "hogql-warehouse-access-control",
        ):
            response = self.client.post(
                self._list_url(),
                data={"name": "models.my_view", "query": {"kind": "HogQLQuery", "query": "select 2"}},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["detail"], detail)
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="models.my_view").exists())

    def test_resource_level_row_on_child_alone_has_no_effect(self):
        # Contract: warehouse_view inherits from warehouse_objects, so resource-level rows
        # keyed on warehouse_view (without resource_id) are intentionally bypassed — only
        # the umbrella warehouse_objects scope counts. The distinguishing assertion is that
        # creator bypass (resolved via access_level_for_object) still returns "manager" on
        # the user's own query, even with a child-only `none` row that would otherwise
        # short-circuit resource access. If has_access_levels_for_resource ever started
        # honoring child rows it would route through access_level_for_resource and lose
        # creator bypass, returning the default ("editor") instead.
        own_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="own_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.viewer_user,
        )
        AccessControl.objects.create(team=self.team, resource="warehouse_view", access_level="none")
        self.client.force_login(self.viewer_user)

        url = f"/api/environments/{self.team.pk}/warehouse_saved_queries/{own_query.id}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Creator bypass: highest level for warehouse_view is "manager".
        self.assertEqual(response.json().get("user_access_level"), "manager")

    def test_object_level_access_grants_through_resource_default_none(self):
        # When the project default is 'none' (no resource access), an object-level grant on a
        # specific saved query still lets the user retrieve and edit that query, while other
        # queries remain blocked. This relies on AccessControlPermission falling back to
        # has_any_specific_access_for_resource.
        other_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="other_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )
        self._create_project_default(access_level="none")
        # Grant editor on this specific saved query (object-level row keyed on warehouse_view).
        self._create_access_control(
            self.viewer_user,
            resource="warehouse_view",
            resource_id=str(self.saved_query.id),
            access_level="editor",
        )
        self.client.force_login(self.viewer_user)

        # The granted query is retrievable and editable.
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_200_OK)
        patch_response = self.client.patch(
            self._detail_url(), data={"name": "renamed_via_object_grant"}, content_type="application/json"
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK)

        # A different query without an object-level grant stays blocked.
        other_url = f"/api/environments/{self.team.pk}/warehouse_saved_queries/{other_query.id}/"
        self.assertEqual(self.client.get(other_url).status_code, status.HTTP_403_FORBIDDEN)


@pytest.mark.ee
class TestSavedQueryLineageAccessControl(WarehouseAccessControlTestMixin):
    resource = "warehouse_objects"

    def _saved_query(self, name: str) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
        )

    def setUp(self):
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="lineage_source",
            connection_id="lineage_connection",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="lineage_",
        )
        self.table = DataWarehouseTable.objects.create(
            name="lineage_table", team=self.team, external_data_source=self.source
        )
        self.upstream = self._saved_query("lineage_upstream")
        self.middle = self._saved_query("lineage_middle")
        self.downstream = self._saved_query("lineage_downstream")

        dag = DAG.objects.create(team=self.team, name="lineage_access_control")
        events_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="events",
            type=NodeType.TABLE,
            properties={"origin": "posthog"},
        )
        table_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name=self.table.name,
            type=NodeType.TABLE,
            properties={"origin": "warehouse", "warehouse_table_id": str(self.table.id)},
        )
        upstream_node = Node.objects.create(
            team=self.team, dag=dag, name=self.upstream.name, saved_query=self.upstream, type=NodeType.VIEW
        )
        middle_node = Node.objects.create(
            team=self.team, dag=dag, name=self.middle.name, saved_query=self.middle, type=NodeType.VIEW
        )
        downstream_node = Node.objects.create(
            team=self.team, dag=dag, name=self.downstream.name, saved_query=self.downstream, type=NodeType.VIEW
        )
        for source, target in (
            (events_node, upstream_node),
            (table_node, upstream_node),
            (upstream_node, middle_node),
            (middle_node, downstream_node),
        ):
            Edge.objects.create(team=self.team, dag=dag, source=source, target=target)

    def _lineage(self, user: User, saved_query: DataWarehouseSavedQuery, action: str, **data: int) -> set[str]:
        self.client.force_login(user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/warehouse_saved_queries/{saved_query.id}/{action}/",
            data,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return set(response.json()[action])

    def _dependencies(self, user: User, saved_query: DataWarehouseSavedQuery) -> dict[str, int]:
        self.client.force_login(user)
        response = self.client.get(
            f"/api/environments/{self.team.pk}/warehouse_saved_queries/{saved_query.id}/dependencies/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()

    def test_lineage_withholds_denied_resources_without_pruning_the_walk(self):
        self.assertEqual(
            self._lineage(self.user, self.downstream, "ancestors"),
            {"events", str(self.table.id), str(self.upstream.id), str(self.middle.id)},
        )
        self.assertEqual(
            self._lineage(self.user, self.upstream, "descendants"),
            {str(self.middle.id), str(self.downstream.id)},
        )

        self._create_access_control(self.viewer_user, access_level="editor")
        self._create_access_control(
            self.viewer_user,
            resource="warehouse_view",
            resource_id=str(self.middle.id),
            access_level="none",
        )
        self._create_access_control(
            self.viewer_user,
            resource="external_data_source",
            resource_id=str(self.source.id),
            access_level="none",
        )

        self.assertEqual(
            self._lineage(self.viewer_user, self.downstream, "ancestors"),
            {"events", str(self.upstream.id)},
        )
        self.assertEqual(
            self._lineage(self.viewer_user, self.upstream, "descendants"),
            {str(self.downstream.id)},
        )

        immediate_ancestors = self._lineage(self.viewer_user, self.upstream, "ancestors", level=1)
        immediate_descendants = self._lineage(self.viewer_user, self.upstream, "descendants", level=1)
        dependencies = self._dependencies(self.viewer_user, self.upstream)
        self.assertEqual(immediate_ancestors, {"events"})
        self.assertEqual(immediate_descendants, set())
        self.assertEqual(dependencies["upstream_count"], len(immediate_ancestors))
        self.assertEqual(dependencies["downstream_count"], len(immediate_descendants))


@pytest.mark.ee
class TestDataWarehouseSavedQueryFolderAccessControl(WarehouseAccessControlTestMixin):
    # Folder resource-level AC goes through warehouse_table via inheritance.
    # Object-level AC on specific folders still keys on "warehouse_view".
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.folder = DataWarehouseSavedQueryFolder.objects.create(
            team=self.team, name="Marketing", created_by=self.user
        )

    def _list_url(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_query_folders/"

    def _detail_url(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_query_folders/{self.folder.id}/"

    def test_folder_list_works_without_restrictions(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self._list_url()).status_code, status.HTTP_200_OK)

    def test_folder_retrieve_respects_warehouse_view_default(self):
        self._create_project_default(access_level="none")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_folder_viewer_can_retrieve(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        response = self.client.get(self._detail_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_folder_viewer_cannot_update(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        response = self.client.patch(self._detail_url(), data={"name": "renamed"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_folder_user_access_level_field_is_present(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        response = self.client.get(self._detail_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json().get("user_access_level"), "viewer")

    def test_folder_object_level_none_blocks_specific_folder(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(
            self.viewer_user, resource="warehouse_view", resource_id=str(self.folder.id), access_level="none"
        )
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_folder_view_count_omits_a_view_the_caller_is_denied(self):
        for name in ("visible_view", "denied_view"):
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"kind": "HogQLQuery", "query": "select 1"},
                created_by=self.user,
                folder=self.folder,
            )
        denied = DataWarehouseSavedQuery.objects.get(team=self.team, name="denied_view")
        self._create_access_control(
            self.viewer_user, resource="warehouse_view", resource_id=str(denied.id), access_level="none"
        )
        self.client.force_login(self.viewer_user)

        response = self.client.get(self._list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["view_count"], 1)

    def test_folder_delete_is_refused_when_it_holds_a_denied_view(self):
        denied = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="denied_view",
            query={"kind": "HogQLQuery", "query": "select 1"},
            created_by=self.user,
            folder=self.folder,
        )
        self._create_access_control(self.editor_user, resource="warehouse_objects", access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(denied.id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        response = self.client.delete(self._detail_url())

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        denied.refresh_from_db()
        self.assertFalse(denied.deleted)
        self.assertTrue(DataWarehouseSavedQueryFolder.objects.filter(id=self.folder.id).exists())
        self.assertNotIn("denied_view", response.content.decode())

    def test_folder_creator_list_filters_out_blocked_other_folder(self):
        # Creator has resource access, but an object-level 'none' on another user's folder excludes it from their list.
        # Creator bypass applies at the queryset filter layer, not at has_permission — so the creator needs
        # at least resource-level access for the list endpoint to return 200.
        other_user = User.objects.create_and_join(self.organization, "otheruser@posthog.com", "testtest")
        other_folder = DataWarehouseSavedQueryFolder.objects.create(team=self.team, name="Other", created_by=other_user)
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        # Object-level AC on folders uses "warehouse_view" (the model's own resource).
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(other_folder.id),
            access_level="none",
            organization_member=membership,
        )
        self.client.force_login(self.user)
        response = self.client.get(self._list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Folder endpoint is unpaginated - response is a flat list of folder dicts
        ids = [f["id"] for f in response.json()]
        self.assertIn(str(self.folder.id), ids)
        self.assertNotIn(str(other_folder.id), ids)


@pytest.mark.ee
@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestMaterializationRequiresCohortAccess(WarehouseAccessControlTestMixin):
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.hidden = Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        AccessControl.objects.create(
            team=self.team, resource="cohort", resource_id=str(self.hidden.pk), access_level="none"
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)

    def _view(self, sql: str, *, is_materialized: bool = False) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="cohort_view",
            query={"kind": "HogQLQuery", "query": sql},
            created_by=self.user,
            is_materialized=is_materialized,
        )

    def _url(self, view: DataWarehouseSavedQuery) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/{view.id}"

    def _hidden_read(self, via: str) -> str:
        if via == "membership_table":
            return f"SELECT person_id FROM cohort_people WHERE cohort_id = {self.hidden.pk}"
        if via == "jev_source":
            return (
                "SELECT person_id, jev(toString(person_id), 'Is this valid?') AS verdict "
                f"FROM static_cohort_people WHERE cohort_id = {self.hidden.pk} LIMIT 10"
            )
        if via == "team_forces_inlining":
            self.team.modifiers = {"inlineCohortCalculation": "always"}
            self.team.save()
            outer = Cohort.objects.create(
                team=self.team,
                name="Includes hidden",
                groups=[{"properties": [{"key": "id", "value": self.hidden.pk, "type": "cohort"}]}],
            )
            return f"SELECT id FROM persons WHERE id IN COHORT {outer.pk}"
        return f"SELECT id FROM persons WHERE id IN COHORT {self.hidden.pk}"

    @parameterized.expand([("membership_table",), ("in_cohort",), ("team_forces_inlining",)])
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_materialize_is_denied_when_the_query_reads_a_hidden_cohort(self, via, _flag):
        view = self._view(self._hidden_read(via))

        response = self.client.post(f"{self._url(view)}/materialize/")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        view.refresh_from_db()
        assert not view.is_materialized

    @parameterized.expand(
        [
            ("materialized", True, {}, "membership_table", status.HTTP_403_FORBIDDEN),
            ("not_materialized", False, {}, "membership_table", status.HTTP_200_OK),
            ("edit_sets_a_cadence", False, {"sync_frequency": "24hour"}, "membership_table", status.HTTP_403_FORBIDDEN),
            ("materialized_team_forces_inlining", True, {}, "team_forces_inlining", status.HTTP_403_FORBIDDEN),
            ("materialized_jev_source", True, {}, "jev_source", status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_query_edit_reading_a_hidden_cohort_is_denied_when_it_builds_a_materialized_table(
        self, _name, is_materialized, extra_body, via, expected_status, _flag
    ):
        view = self._view("SELECT 1 AS one", is_materialized=is_materialized)
        sql = self._hidden_read(via)

        response = self.client.patch(
            f"{self._url(view)}/",
            {
                "query": {"kind": "HogQLQuery", "query": sql},
                "types": [["person_id", "UUID"]],
                "edited_history_id": str(view.query_revision),
                **extra_body,
            },
            format="json",
        )

        assert response.status_code == expected_status, response.content
        view.refresh_from_db()
        assert ((view.query or {}).get("query") == sql) == (expected_status == status.HTTP_200_OK)

    def test_query_edit_is_denied_when_the_view_materializes_after_validation(self):
        view = self._view("SELECT 1 AS one")
        sql = self._hidden_read("membership_table")

        def materialize_lands_after_validation(_serializer, _attrs, _incremental):
            DataWarehouseSavedQuery.objects.filter(pk=view.pk).update(is_materialized=True)
            return False

        with patch.object(
            DataWarehouseSavedQuerySerializer,
            "_changes_what_materializes",
            autospec=True,
            side_effect=materialize_lands_after_validation,
        ):
            response = self.client.patch(
                f"{self._url(view)}/",
                {
                    "query": {"kind": "HogQLQuery", "query": sql},
                    "types": [["person_id", "UUID"]],
                    "edited_history_id": str(view.query_revision),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        view.refresh_from_db()
        assert (view.query or {}).get("query") != sql

    @parameterized.expand(
        [
            ("materialized", True, False, status.HTTP_403_FORBIDDEN),
            ("not_materialized", False, False, status.HTTP_200_OK),
            ("deleted_materialized", True, True, status.HTTP_200_OK),
        ]
    )
    def test_query_edit_reading_a_hidden_cohort_on_a_view_another_view_reads(
        self, _name, downstream_materialized, downstream_deleted, expected_status
    ):
        upstream = self._view("SELECT 1 AS person_id")
        downstream = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="downstream_view",
            query={"kind": "HogQLQuery", "query": "SELECT person_id FROM cohort_view"},
            created_by=self.user,
            is_materialized=downstream_materialized,
            deleted=downstream_deleted,
        )
        dag = DAG.objects.create(team=self.team, name="Default")
        Edge.objects.create(
            team=self.team,
            dag=dag,
            source=Node.objects.create(
                team=self.team, dag=dag, name=upstream.name, saved_query=upstream, type=NodeType.VIEW
            ),
            target=Node.objects.create(
                team=self.team, dag=dag, name=downstream.name, saved_query=downstream, type=NodeType.MAT_VIEW
            ),
        )
        sql = self._hidden_read("membership_table")

        response = self.client.patch(
            f"{self._url(upstream)}/",
            {
                "query": {"kind": "HogQLQuery", "query": sql},
                "types": [["person_id", "UUID"]],
                "edited_history_id": str(upstream.query_revision),
            },
            format="json",
        )

        assert response.status_code == expected_status, response.content
        upstream.refresh_from_db()
        assert ((upstream.query or {}).get("query") == sql) == (expected_status == status.HTTP_200_OK)

    @parameterized.expand([("no_cohort_is_hidden",), ("reads_a_readable_cohort_while_another_is_hidden",)])
    @patch.object(DataWarehouseSavedQuery, "schedule_materialization")
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_materialize_is_allowed(self, case, _flag, _schedule):
        if case == "no_cohort_is_hidden":
            AccessControl.objects.filter(team=self.team, resource="cohort").delete()
            view = self._view(self._hidden_read("membership_table"))
        else:
            visible = Cohort.objects.create(team=self.team, name="Visible", is_static=True)
            view = self._view(f"SELECT id FROM persons WHERE id IN COHORT {visible.pk}")

        response = self.client.post(f"{self._url(view)}/materialize/")

        assert response.status_code == status.HTTP_200_OK, response.content
        view.refresh_from_db()
        assert view.is_materialized

    @patch.object(DataWarehouseSavedQuery, "schedule_materialization")
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_replacing_a_hidden_cohort_read_while_setting_a_cadence_checks_the_new_query(self, _flag, _schedule):
        view = self._view(self._hidden_read("membership_table"))
        dag = DAG.objects.create(team=self.team, name="dag")
        Node.objects.create(team=self.team, dag=dag, name=view.name, saved_query=view, type=NodeType.VIEW)

        response = self.client.patch(
            f"{self._url(view)}/",
            {
                "query": {"kind": "HogQLQuery", "query": "SELECT 1 AS one"},
                "types": [["one", "Int64"]],
                "edited_history_id": str(view.query_revision),
                "sync_frequency": "24hour",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        view.refresh_from_db()
        assert view.query["query"] == "SELECT 1 AS one"

    @parameterized.expand(
        [
            (
                "longer_lookback_cohort_hidden",
                True,
                {"enabled": True, "lookback_seconds": 3600},
                status.HTTP_403_FORBIDDEN,
            ),
            ("full_refresh_cohort_hidden", True, {"enabled": False}, status.HTTP_403_FORBIDDEN),
            ("longer_lookback_cohort_readable", False, {"enabled": True, "lookback_seconds": 3600}, status.HTTP_200_OK),
        ]
    )
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_changing_the_incremental_settings_of_a_materialized_view_checks_its_stored_query(
        self, _name, hidden, settings, expected_status, _flag
    ):
        if not hidden:
            AccessControl.objects.filter(team=self.team, resource="cohort").delete()
        view = self._view(
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events "
            f"WHERE person_id IN COHORT {self.hidden.pk} GROUP BY day",
            is_materialized=True,
        )
        stored = {"enabled": True, "incremental_key": "day", "unique_key": ["day"], "lookback_seconds": 0}
        DataWarehouseSavedQuery.objects.filter(pk=view.pk).update(incremental_config=stored)

        response = self.client.patch(
            f"{self._url(view)}/",
            {"incremental": {"incremental_key": "day", "unique_key": ["day"], **settings}},
            format="json",
        )

        assert response.status_code == expected_status, response.content
        view.refresh_from_db()
        assert (view.incremental_config == stored) == (expected_status == status.HTTP_403_FORBIDDEN)

    @parameterized.expand([("settings_alone", False), ("with_the_unchanged_query", True)])
    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_clearing_the_incremental_settings_of_a_view_that_does_not_materialize_needs_no_cohort_access(
        self, _name, resubmit_query, _flag
    ):
        view = self._view(
            "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events "
            f"WHERE person_id IN COHORT {self.hidden.pk} GROUP BY day"
        )
        DataWarehouseSavedQuery.objects.filter(pk=view.pk).update(
            incremental_config={"enabled": True, "incremental_key": "day", "unique_key": ["day"], "lookback_seconds": 0}
        )
        body: dict = {"incremental": None}
        if resubmit_query:
            body.update(query=view.query, edited_history_id=str(view.query_revision))

        response = self.client.patch(f"{self._url(view)}/", body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        view.refresh_from_db()
        assert view.incremental_config is None


@pytest.mark.ee
@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestMaterializationRequiresUnderlyingAccess(WarehouseAccessControlTestMixin):
    """Enabling materialization publishes a view's rows under the view's own access rules, so it has
    to be gated on the requester's access to what the query reads - not just on the view."""

    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.credential = DataWarehouseCredential.objects.create(
            access_key="key", access_secret="secret", team=self.team
        )
        self.table = DataWarehouseTable.objects.create(
            name="restricted_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=self.credential,
            url_pattern="s3://bucket/restricted/*",
            columns={"id": "String"},
        )
        # Authored by someone who could read the table; the restricted user only materializes it.
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="view_over_restricted",
            query={"kind": "HogQLQuery", "query": "select id from restricted_table"},
            created_by=self.user,
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_table", resource_id=str(self.table.id), access_level="none"
        )
        self.client.force_login(self.editor_user)

    def _base(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.view.id}"

    def test_materialize_denied_when_the_query_reads_a_denied_table(self):
        response = self.client.post(f"{self._base()}/materialize/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.view.refresh_from_db()
        self.assertFalse(self.view.is_materialized)

    def test_scheduling_denied_when_the_query_reads_a_denied_table(self):
        # Same grant by another name: a sync frequency is what actually schedules the runs.
        response = self.client.patch(f"{self._base()}/", {"sync_frequency": "24hour"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_running_the_dag_node_is_denied_when_the_query_reads_a_denied_table(self):
        # The run workflow sets is_materialized itself, so running a node publishes the same rows
        # that `materialize` would - a separate door onto the same declassification.
        dag = DAG.objects.create(team=self.team, name="dag")
        node = Node.objects.create(
            team=self.team, dag=dag, name=self.view.name, saved_query=self.view, type=NodeType.VIEW
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/data_modeling_nodes/{node.id}/run/",
            {"direction": "downstream"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand([("plain_run", {}), ("full_refresh", {"full_refresh": True})])
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_running_the_view_is_denied_when_the_query_reads_a_denied_table(self, _name, body, mock_sync_connect):
        dag = DAG.objects.create(team=self.team, name="dag")
        Node.objects.create(team=self.team, dag=dag, name=self.view.name, saved_query=self.view, type=NodeType.VIEW)
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(f"{self._base()}/run/", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        mock_client.start_workflow.assert_not_called()

    def test_materializing_the_node_is_denied_when_the_query_reads_a_denied_table(self):
        # The single-node endpoint dispatches the same materialization workflow as `run`, so it is
        # yet another door onto the same declassification.
        dag = DAG.objects.create(team=self.team, name="dag")
        node = Node.objects.create(
            team=self.team, dag=dag, name=self.view.name, saved_query=self.view, type=NodeType.VIEW
        )

        response = self.client.post(f"/api/environments/{self.team.pk}/data_modeling_nodes/{node.id}/materialize/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_materialize_allowed_without_a_table_denial(self):
        AccessControl.objects.filter(resource="warehouse_table", resource_id=str(self.table.id)).delete()

        response = self.client.post(f"{self._base()}/materialize/")

        self.assertNotEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def _view_node(self, dag: DAG, name: str, sql: str, *, reads: Node | None = None) -> Node:
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": sql},
            columns={
                "event": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True},
                "ts": {"hogql": "DateTimeDatabaseField", "clickhouse": "DateTime64(6, 'UTC')", "valid": True},
            },
            created_by=self.user,
        )
        node = Node.objects.create(team=self.team, dag=dag, name=name, saved_query=saved_query, type=NodeType.VIEW)
        if reads is not None:
            Edge.objects.create(team=self.team, dag=dag, source=reads, target=node)
        return node

    def _downstream_of_a_view(self) -> dict[str, Node]:
        dag = DAG.objects.create(team=self.team, name="dag")
        picked = self._view_node(dag, "daily_events", "select event, timestamp as ts from events")
        broken = self._view_node(
            dag, "daily_counts", "select day, count() from daily_events group by day", reads=picked
        )
        return {
            "picked": picked,
            "sibling": self._view_node(dag, "event_names", "select event from daily_events", reads=picked),
            "broken": broken,
            "under_broken": self._view_node(dag, "weekly_counts", "select count() from daily_counts", reads=broken),
        }

    def _temporal(self, mock_sync_connect: Mock) -> AsyncMock:
        client = AsyncMock()
        not_running = Mock(describe=AsyncMock(side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")))
        client.get_workflow_handle = Mock(return_value=not_running)
        mock_sync_connect.return_value = client
        return client

    def _run(self, path: str, node: Node, body: dict):
        if path == "node":
            url = f"/api/environments/{self.team.pk}/data_modeling_nodes/{node.id}/run/"
        else:
            url = f"/api/environments/{self.team.pk}/warehouse_saved_queries/{node.saved_query_id}/run/"
        return self.client.post(url, body, format="json")

    RELATED_RUNS = [
        ("node_run", "node", {"direction": "downstream"}),
        ("saved_query_run", "saved_query", {"direction": "downstream"}),
        ("trino_run", "saved_query", {"direction": "downstream", "engine": "trino"}),
    ]

    @parameterized.expand(RELATED_RUNS)
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_a_descendant_that_does_not_resolve_is_left_out_of_the_run_with_its_downstream(
        self, _name, path, body, mock_sync_connect, mock_shadow_enabled
    ):
        mock_shadow_enabled.return_value = True
        client = self._temporal(mock_sync_connect)
        nodes = self._downstream_of_a_view()

        response = self._run(path, nodes["picked"], body)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        expected_run = sorted([str(nodes["picked"].id), str(nodes["sibling"].id)])
        self.assertEqual(response.json()["node_ids"], expected_run)
        self.assertEqual(client.start_workflow.call_args.args[1]["node_ids"], expected_run)
        skipped = {entry["node_id"]: entry for entry in response.json()["skipped"]}
        self.assertEqual(set(skipped), {str(nodes["broken"].id), str(nodes["under_broken"].id)})
        self.assertEqual(skipped[str(nodes["broken"].id)]["name"], "daily_counts")
        self.assertIn("Unable to resolve field: day", skipped[str(nodes["broken"].id)]["reason"])

    @parameterized.expand(RELATED_RUNS)
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_a_descendant_that_reads_a_denied_table_still_refuses_the_run(
        self, _name, path, body, mock_sync_connect, mock_shadow_enabled
    ):
        mock_shadow_enabled.return_value = True
        client = self._temporal(mock_sync_connect)
        nodes = self._downstream_of_a_view()
        self._view_node(nodes["picked"].dag, "restricted_ids", "select id from restricted_table", reads=nodes["picked"])

        response = self._run(path, nodes["picked"], body)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertIn("restricted_table", response.json()["detail"])
        client.start_workflow.assert_not_called()

    @parameterized.expand(
        [
            *RELATED_RUNS,
            ("node_run_upstream", "node", {"direction": "upstream"}),
            ("trino_run_of_one_view", "saved_query", {"engine": "trino"}),
            ("saved_query_run_of_one_view", "saved_query", {}),
            ("node_materialize", "node_materialize", {}),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.is_managed_warehouse_shadow_enabled")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_running_a_view_that_does_not_resolve_is_a_bad_request(
        self, _name, path, body, mock_sync_connect, mock_shadow_enabled
    ):
        mock_shadow_enabled.return_value = True
        client = self._temporal(mock_sync_connect)
        nodes = self._downstream_of_a_view()

        if path == "node_materialize":
            response = self.client.post(
                f"/api/environments/{self.team.pk}/data_modeling_nodes/{nodes['broken'].id}/materialize/"
            )
        else:
            response = self._run(path, nodes["broken"], body)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertIn("Unable to resolve field: day", response.json()["detail"])
        client.start_workflow.assert_not_called()


@pytest.mark.ee
class TestSyncFrequencyBoundsAccessControl(WarehouseAccessControlTestMixin):
    """The cadence bounds name what blocks a cadence, so they answer to the same grants the rest does."""

    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.upstream = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="upstream_view",
            query={"kind": "HogQLQuery", "query": "select 1 as event"},
            created_by=self.user,
        )
        self.consumer = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="consumer_view",
            query={"kind": "HogQLQuery", "query": "select event from upstream_view"},
            created_by=self.user,
        )
        dag = DAG.objects.create(team=self.team, name="dag")
        self.upstream_node = Node.objects.create(
            team=self.team, dag=dag, name=self.upstream.name, saved_query=self.upstream, type=NodeType.VIEW
        )
        self.consumer_node = Node.objects.create(
            team=self.team, dag=dag, name=self.consumer.name, saved_query=self.consumer, type=NodeType.VIEW
        )
        Edge.objects.create(team=self.team, dag=dag, source=self.upstream_node, target=self.consumer_node)
        set_declared_target(self.consumer_node, timedelta(hours=6))

    def _read_upstream(self) -> tuple[dict, str]:
        response = self.client.get(f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.upstream.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()["sync_frequency_bounds"], response.content.decode()

    def _deny_the_consumer(self, user):
        self._create_access_control(
            user, resource="warehouse_view", resource_id=str(self.consumer.id), access_level="none"
        )

    def test_a_denied_consumer_sets_the_bound_without_being_named(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._deny_the_consumer(self.viewer_user)
        self.client.force_login(self.viewer_user)

        bounds, body = self._read_upstream()

        # The bound itself survives: the caller still learns 24hour is out, and that a consumer did it.
        self.assertEqual(bounds["ceiling"]["label"], "6 hours")
        self.assertIsNone(bounds["ceiling"]["blocker"])
        blocked = {option["cadence"]: option for option in bounds["options"] if not option["allowed"]}
        self.assertEqual(blocked["24hour"]["blocked_by"], "consumer")
        self.assertIsNone(blocked["24hour"]["blocker"])
        # Neither the name nor the node id reaches the wire.
        self.assertNotIn("consumer_view", body)
        self.assertNotIn(str(self.consumer_node.id), body)

    def test_the_same_consumer_is_named_for_a_caller_who_may_read_it(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)

        bounds, body = self._read_upstream()

        self.assertEqual(bounds["ceiling"]["blocker"]["name"], "consumer_view")
        self.assertEqual(bounds["ceiling"]["blocker"]["id"], str(self.consumer_node.id))
        self.assertIn("consumer_view", body)

    def test_a_refused_cadence_withholds_the_name_the_read_withheld(self):
        self._create_access_control(self.editor_user, access_level="editor")
        self._deny_the_consumer(self.editor_user)
        self.client.force_login(self.editor_user)

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.upstream.id}/",
                {"sync_frequency": "24hour"},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        detail = response.content.decode()
        self.assertNotIn("consumer_view", detail)
        self.assertIn("6 hours", detail)

    def test_a_refused_cadence_names_the_consumer_for_a_caller_who_may_read_it(self):
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.upstream.id}/",
                {"sync_frequency": "24hour"},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertIn("consumer_view", response.content.decode())

    def test_a_refusal_names_nothing_when_the_caller_passes_no_visible_names(self):
        """The default the endpoints API depends on: `schedule_materialization` re-raises this
        refusal and the endpoints materialization view returns its text verbatim, with no per-user
        name map to hand down. Naming by default there would leak past every grant."""
        from products.data_modeling.backend.facade.api import (
            UnsatisfiableFrequencyError,
            apply_saved_query_frequency_target,
        )

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            with self.assertRaises(UnsatisfiableFrequencyError) as caught:
                apply_saved_query_frequency_target(self.upstream, timedelta(days=1))

        message = str(caught.exception)
        self.assertNotIn("consumer_view", message)
        self.assertNotIn(str(self.consumer_node.id), message)
        # Still actionable: it names the cadence to pick instead, just not who withheld the other.
        self.assertIn("6 hours", message)


@pytest.mark.ee
class TestSyncFrequencyTableBlockerAccessControl(WarehouseAccessControlTestMixin):
    """A source table sets the floor, and is named only for a caller who may read the table itself."""

    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="downstream_view",
            query={"kind": "HogQLQuery", "query": "select 1 as event"},
            created_by=self.user,
        )
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="posthog_test_",
        )
        # The FK, not just the schema link: it is what `warehouse_table` falls back through, and
        # what the import pipeline sets on a real imported table.
        self.table = DataWarehouseTable.objects.create(
            name="stripe_charges", team=self.team, external_data_source=self.source
        )
        ExternalDataSchema.objects.create(
            name="stripe_charges",
            team=self.team,
            source=self.source,
            table=self.table,
            sync_frequency_interval=timedelta(hours=6),
        )
        dag = DAG.objects.create(team=self.team, name="dag")
        source_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="stripe_charges",
            type=NodeType.TABLE,
            properties={"origin": "warehouse", "warehouse_table_id": str(self.table.id)},
        )
        self.view_node = Node.objects.create(
            team=self.team, dag=dag, name=self.view.name, saved_query=self.view, type=NodeType.VIEW
        )
        Edge.objects.create(team=self.team, dag=dag, source=source_node, target=self.view_node)

    def _read_view(self) -> tuple[dict, str]:
        response = self.client.get(f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.view.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()["sync_frequency_bounds"], response.content.decode()

    def test_the_source_table_is_named_for_a_caller_who_may_read_it(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)

        bounds, body = self._read_view()

        self.assertEqual(bounds["floor"]["label"], "6 hours")
        self.assertEqual(bounds["floor"]["blocker"]["name"], "stripe_charges")
        self.assertIn("stripe_charges", body)

    @parameterized.expand(
        [
            # Denying the table itself, and denying the source it came from: `warehouse_table` falls
            # back to `external_data_source`, so a deny on the source has to withhold the name too.
            ("table_denied", "warehouse_table"),
            ("source_denied", "external_data_source"),
        ]
    )
    def test_a_denied_source_table_sets_the_floor_without_being_named(self, _name, resource):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(
            self.viewer_user,
            resource=resource,
            resource_id=str(self.table.id if resource == "warehouse_table" else self.source.id),
            access_level="none",
        )
        self.client.force_login(self.viewer_user)

        bounds, body = self._read_view()

        # The floor still applies and still says a source set it. Only the identity is withheld.
        self.assertEqual(bounds["floor"]["label"], "6 hours")
        self.assertIsNone(bounds["floor"]["blocker"])
        blocked = {option["cadence"]: option for option in bounds["options"] if not option["allowed"]}
        self.assertEqual(blocked["15min"]["blocked_by"], "source")
        self.assertIsNone(blocked["15min"]["blocker"])
        self.assertNotIn("stripe_charges", body)


@pytest.mark.ee
class TestSyncFrequencyDuplicateResourceAcrossDags(WarehouseAccessControlTestMixin):
    """A grant covers a resource, not a node: a table holding a node in two DAGs is named in both."""

    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="downstream_view",
            query={"kind": "HogQLQuery", "query": "select 1 as event"},
            created_by=self.user,
        )
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="posthog_test_",
        )
        # Deliberately no schema: a source with no sync schedule is what lands in best-effort, and
        # best-effort ids union across DAGs. That union is the one place a single resource reaches
        # the payload under two node ids.
        self.table = DataWarehouseTable.objects.create(
            name="unscheduled_source", team=self.team, external_data_source=self.source
        )
        for dag_name in ("dag_one", "dag_two"):
            dag = DAG.objects.create(team=self.team, name=dag_name)
            source_node = Node.objects.create(
                team=self.team,
                dag=dag,
                name="unscheduled_source",
                type=NodeType.TABLE,
                properties={"origin": "warehouse", "warehouse_table_id": str(self.table.id)},
            )
            view_node = Node.objects.create(
                team=self.team, dag=dag, name=self.view.name, saved_query=self.view, type=NodeType.VIEW
            )
            Edge.objects.create(team=self.team, dag=dag, source=source_node, target=view_node)

    def _read_view(self) -> dict:
        response = self.client.get(f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.view.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        return response.json()["sync_frequency_bounds"]

    def test_a_readable_table_is_named_through_every_dag_that_holds_a_node_for_it(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)

        bounds = self._read_view()

        self.assertTrue(bounds["best_effort_sources"], "the unscheduled source should reach the payload")
        self.assertTrue(all(source["name"] == "unscheduled_source" for source in bounds["best_effort_sources"]))
        # The caller may read the only table involved, so nothing is cut and the copy says so.
        self.assertFalse(bounds["best_effort_sources_withheld"])

    def test_a_denied_table_stays_withheld_through_every_dag(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(
            self.viewer_user, resource="warehouse_table", resource_id=str(self.table.id), access_level="none"
        )
        self.client.force_login(self.viewer_user)

        bounds = self._read_view()

        self.assertTrue(bounds["best_effort_sources_withheld"])
        self.assertEqual(bounds["best_effort_sources"], [])


@pytest.mark.ee
class TestRefusedDeleteAccessControl(WarehouseAccessControlTestMixin):
    """A refused delete names what reads the view, so it answers to the same grants a read does."""

    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.upstream = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="upstream_view",
            query={"kind": "HogQLQuery", "query": "select 1 as event"},
            created_by=self.user,
        )
        self.dag = DAG.objects.create(team=self.team, name="dag")
        self.upstream_node = Node.objects.create(
            team=self.team, dag=self.dag, name=self.upstream.name, saved_query=self.upstream, type=NodeType.VIEW
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)

    def _add_consumer(self, name: str) -> tuple[DataWarehouseSavedQuery, Node]:
        consumer = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": f"select event from {self.upstream.name}"},
            created_by=self.user,
        )
        node = Node.objects.create(team=self.team, dag=self.dag, name=name, saved_query=consumer, type=NodeType.VIEW)
        Edge.objects.create(team=self.team, dag=self.dag, source=self.upstream_node, target=node)
        return consumer, node

    def _deny(self, saved_query: DataWarehouseSavedQuery) -> None:
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(saved_query.id), access_level="none"
        )

    def _delete_upstream(self):
        return self.client.delete(f"/api/environments/{self.team.pk}/warehouse_saved_queries/{self.upstream.id}/")

    def test_a_denied_dependent_view_blocks_the_delete_without_being_named(self):
        consumer, consumer_node = self._add_consumer("consumer_view")
        self._deny(consumer)

        response = self._delete_upstream()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        body = response.content.decode()
        self.assertEqual(
            response.json()["detail"],
            "Can't delete upstream_view yet. Something you don't have access to reads from it. "
            "Ask a project admin to find what depends on it.",
        )
        self.assertNotIn("consumer_view", body)
        self.assertNotIn(str(consumer_node.id), body)

    def test_a_metric_blocks_the_delete_without_being_named_for_a_caller_denied_the_catalog(self):
        metric_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="weekly_active_accounts",
            type=NodeType.METRIC,
            metric_id=uuid.uuid4(),
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.upstream_node, target=metric_node)
        self._create_project_default(resource="data_catalog", access_level="none")

        response = self._delete_upstream()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(
            response.json()["detail"],
            "Can't delete upstream_view yet. Something you don't have access to reads from it. "
            "Ask a project admin to find what depends on it.",
        )
        self.assertNotIn("weekly_active_accounts", response.content.decode())

    def test_a_visible_dependent_is_named_while_a_denied_one_beside_it_is_not(self):
        self._add_consumer("visible_view")
        denied, denied_node = self._add_consumer("denied_view")
        self._deny(denied)

        response = self._delete_upstream()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        payload = response.json()
        self.assertIn("visible_view (view)", payload["detail"])
        self.assertIn("Something you don't have access to reads from it too", payload["detail"])
        self.assertNotIn("denied_view", response.content.decode())
        self.assertNotIn(str(denied_node.id), response.content.decode())
        self.assertEqual(payload["extra"], {"node_id": str(self.upstream_node.id)})


class TestFrequencyBoundsPayloadAccess(SimpleTestCase):
    @parameterized.expand([("visible", {"upstream": "upstream_view"}, True), ("withheld", {}, False)])
    def test_a_pinned_floor_is_marked_only_when_its_view_is_visible(self, _name, visible_names, expected):
        resolved = SavedQueryFrequencyBounds(
            bounds=TargetBounds(options=(), floor=Bound(value=timedelta(hours=6), blocker="upstream")),
            names={},
            identities={},
            best_effort_source_ids=set(),
            max_data_age=timedelta(0),
            speeds_up={},
            pinned=False,
            floor_pinned=True,
        )

        floor = _frequency_bounds_payload(resolved, visible_names)["floor"]

        self.assertEqual(floor["pinned"], expected)
