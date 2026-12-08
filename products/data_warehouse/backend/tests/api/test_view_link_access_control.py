import uuid
from datetime import timedelta

import pytest

from parameterized import parameterized
from rest_framework import status

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource
from products.warehouse_sources.backend.facade.testing import WarehouseAccessControlTestMixin
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


@pytest.mark.ee
class TestViewLinkAccessControl(WarehouseAccessControlTestMixin):
    # ViewLinkViewSet scope_object = "warehouse_view", which inherits from
    # "warehouse_objects" in RESOURCE_INHERITANCE_MAP — grant at the umbrella.
    resource = "warehouse_objects"

    def _list_url(self) -> str:
        return f"/api/environments/{self.team.pk}/warehouse_view_links/"

    def _join_payload(self) -> dict:
        return {
            "source_table_name": "events",
            "joining_table_name": "persons",
            "source_table_key": "uuid",
            "joining_table_key": "id",
            "field_name": "some_field",
            "configuration": None,
        }

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_201_CREATED),
        ]
    )
    def test_create_join_access_level_matrix(self, access_level, expected_status):
        user = self.viewer_user if access_level == "viewer" else self.editor_user
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)

        response = self.client.post(self._list_url(), data=self._join_payload())
        self.assertEqual(response.status_code, expected_status)

    def test_project_default_none_blocks_join_creation(self):
        self._create_project_default(access_level="none")
        self.client.force_login(self.viewer_user)

        response = self.client.post(self._list_url(), data=self._join_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_viewer_can_list_joins(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)

        response = self.client.get(self._list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def _deny_join_target(self, user, target: str) -> str:
        if target in ("model_alias", "deleted_view"):
            view = DataWarehouseSavedQuery.objects.create(
                team=self.team, name="secret_view", query={"kind": "HogQLQuery", "query": "select 1"}
            )
            self._create_access_control(user, resource="warehouse_view", resource_id=str(view.id), access_level="none")
            if target == "deleted_view":
                view.soft_delete()
            return "models.secret_view"
        source = None
        if target == "direct_access_table":
            source = ExternalDataSource.objects.create(
                team=self.team,
                source_id=str(uuid.uuid4()),
                connection_id=str(uuid.uuid4()),
                status=ExternalDataSource.Status.RUNNING,
                source_type=ExternalDataSourceType.POSTGRES,
                access_method=ExternalDataSource.AccessMethod.DIRECT,
                job_inputs={},
            )
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="stripe_customers",
            format="Parquet",
            url_pattern="s3://bucket/x",
            external_data_source=source,
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "valid": True}},
        )
        self._create_access_control(user, resource="warehouse_table", resource_id=str(table.id), access_level="none")
        return "stripe_customers"

    @parameterized.expand([("table",), ("model_alias",), ("deleted_view",), ("direct_access_table",)])
    def test_joins_on_a_target_the_member_cannot_read_are_hidden(self, target: str):
        self._create_access_control(self.viewer_user, access_level="viewer")
        name = self._deny_join_target(self.viewer_user, target)
        readable = DataWarehouseJoin.objects.create(team=self.team, **self._join_payload())
        denied = DataWarehouseJoin.objects.create(
            team=self.team, **{**self._join_payload(), "joining_table_name": name, "field_name": "stripe"}
        )
        self.client.force_login(self.viewer_user)

        listed = self.client.get(self._list_url())
        retrieved = self.client.get(f"{self._list_url()}{denied.id}/")

        self.assertEqual([row["id"] for row in listed.json()["results"]], [str(readable.id)])
        self.assertEqual(retrieved.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_readable_view_that_reuses_a_deleted_view_name_shows_only_its_own_joins(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        name = self._deny_join_target(self.viewer_user, "deleted_view")
        join_on_the_deleted_view = DataWarehouseJoin.objects.create(
            team=self.team, **{**self._join_payload(), "joining_table_name": name, "field_name": "old"}
        )
        DataWarehouseJoin.objects.filter(id=join_on_the_deleted_view.id).update(
            created_at=join_on_the_deleted_view.created_at - timedelta(days=1)
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="secret_view", query={"kind": "HogQLQuery", "query": "select 1"}
        )
        join = DataWarehouseJoin.objects.create(team=self.team, **{**self._join_payload(), "joining_table_name": name})
        self.client.force_login(self.viewer_user)

        listed = self.client.get(self._list_url())
        retrieved = self.client.get(f"{self._list_url()}{join_on_the_deleted_view.id}/")

        self.assertEqual([row["id"] for row in listed.json()["results"]], [str(join.id)])
        self.assertEqual(retrieved.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [("create", "denied"), ("retarget", "denied"), ("validate", "denied"), ("retarget", "missing")]
    )
    def test_a_join_cannot_name_a_table_the_member_cannot_read(self, write: str, target: str):
        self._create_access_control(self.editor_user, access_level="editor")
        name = self._deny_join_target(self.editor_user, "table") if target == "denied" else "no_such_table"
        join = DataWarehouseJoin.objects.create(team=self.team, **self._join_payload())
        self.client.force_login(self.editor_user)
        payload = {**self._join_payload(), "joining_table_name": name, "field_name": "stripe"}

        if write == "create":
            response = self.client.post(self._list_url(), data=payload)
        elif write == "retarget":
            response = self.client.patch(
                f"{self._list_url()}{join.id}/", data={"joining_table_name": name}, content_type="application/json"
            )
        else:
            response = self.client.post(f"{self._list_url()}validate/", data=payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["detail"], f"Invalid table: {name}")
        join.refresh_from_db()
        self.assertEqual(join.joining_table_name, "persons")
        self.assertEqual(DataWarehouseJoin.objects.filter(team=self.team).count(), 1)
