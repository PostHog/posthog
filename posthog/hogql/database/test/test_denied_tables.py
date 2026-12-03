from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.hogql.database.database import Database, denied_table_names

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet, DataWarehouseSavedQuery
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind, ExternalDataSourceType

_COLUMNS = {"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}}
_ALL_WAREHOUSE_NAMES = {
    "plain_table",
    "acme_stripe_charges",
    "stripe.acme.charges",
    "revenue_view",
    "endpoint_view",
    "materialized_view",
    "deleted_view_backing",
}
_EVERY_RESOURCE = [("warehouse_objects", None), ("external_data_source", None)]


class TestDeniedTableNames(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="acme",
            connection_id="acme",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="acme",
        )
        DataWarehouseTable.objects.create(
            name="plain_table",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/plain/*",
            columns=_COLUMNS,
        )
        self.sourced_table = DataWarehouseTable.objects.create(
            name="acme_stripe_charges",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/charges/*",
            external_data_source=source,
            columns=_COLUMNS,
        )
        for view_name, deleted in (("materialized_view", False), ("deleted_view", True)):
            materialized = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=view_name,
                deleted=deleted,
                query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            )
            materialized.table = DataWarehouseTable.objects.create(
                name=f"{view_name}_backing",
                format="Parquet",
                team=self.team,
                credential=credential,
                url_pattern=f"https://bucket.s3/{materialized.folder_path}/{view_name}/*",
                columns=_COLUMNS,
            )
            materialized.save()
        direct_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="direct",
            connection_id="direct",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
        )
        DataWarehouseTable.objects.create(
            name="direct_table",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/direct/*",
            external_data_source=direct_source,
            columns=_COLUMNS,
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="system.reserved_view", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="managed_view",
            managed_viewset=DataWarehouseManagedViewSet.objects.create(
                team=self.team, kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS
            ),
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="trino_view",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT 1 AS id",
                "executionTarget": "managed_trino",
                "sendRawQuery": True,
            },
        )
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="revenue_view", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="endpoint_view",
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT 1 AS id",
                "executionTarget": "managed_trino",
                "sendRawQuery": True,
            },
        )

    @parameterized.expand(
        [
            ("organization_admin", OrganizationMembership.Level.ADMIN, _EVERY_RESOURCE, False, set()),
            (
                "member_denied_a_table_and_a_view",
                OrganizationMembership.Level.MEMBER,
                [("warehouse_table", "sourced_table"), ("warehouse_view", "view")],
                False,
                {"acme_stripe_charges", "stripe.acme.charges", "revenue_view"},
            ),
            ("member_without_denials", OrganizationMembership.Level.MEMBER, [], False, set()),
            (
                "member_denied_every_table_and_view",
                OrganizationMembership.Level.MEMBER,
                _EVERY_RESOURCE,
                False,
                _ALL_WAREHOUSE_NAMES,
            ),
            (
                "member_denied_every_table_and_view_with_managed_views",
                OrganizationMembership.Level.MEMBER,
                _EVERY_RESOURCE,
                True,
                {*_ALL_WAREHOUSE_NAMES, "managed_view"},
            ),
        ]
    )
    def test_matches_the_denials_of_a_full_build(
        self,
        _name: str,
        level: OrganizationMembership.Level,
        denials: list[tuple[str, str | None]],
        managed_views_enabled: bool,
        expected_warehouse_denials: set[str],
    ) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()
        for resource, denied_object in denials:
            create_access_control(
                team_id=self.team.id,
                resource=resource,
                resource_id=str(getattr(self, denied_object).id) if denied_object else None,
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        enabled_flags = {"hogql-warehouse-access-control"} | ({"managed-viewsets"} if managed_views_enabled else set())

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda key, *args, **kwargs: key in enabled_flags,
        ):
            lean = denied_table_names(self.team, self.user, UserAccessControl(user=self.user, team=self.team))
            built = Database.create_for(team=self.team, user=self.user)._denied_tables

        assert lean == built
        assert {name for name in lean if not name.startswith("system.")} == expected_warehouse_denials
