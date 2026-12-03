from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.hogql.database.database import Database, denied_table_names

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

_COLUMNS = {"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}}
_ALL_WAREHOUSE_NAMES = {
    "plain_table",
    "acme_stripe_charges",
    "stripe.acme.charges",
    "revenue_view",
    "endpoint_view",
    "materialized_view",
}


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
        materialized = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="materialized_view", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        materialized.table = DataWarehouseTable.objects.create(
            name="materialized_view_backing",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern=f"https://bucket.s3/{materialized.folder_path}/materialized_view/*",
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
            ("organization_admin", OrganizationMembership.Level.ADMIN, False, True, set()),
            (
                "member_denied_a_table_and_a_view",
                OrganizationMembership.Level.MEMBER,
                True,
                True,
                {"acme_stripe_charges", "stripe.acme.charges", "revenue_view"},
            ),
            ("member_without_object_denials", OrganizationMembership.Level.MEMBER, False, True, set()),
            ("no_user", OrganizationMembership.Level.MEMBER, False, False, _ALL_WAREHOUSE_NAMES),
        ]
    )
    def test_matches_the_denials_of_a_full_build(
        self,
        _name: str,
        level: OrganizationMembership.Level,
        deny_objects: bool,
        with_user: bool,
        expected_warehouse_denials: set[str],
    ) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()
        if deny_objects:
            for resource, resource_id in (
                ("warehouse_table", str(self.sourced_table.id)),
                ("warehouse_view", str(self.view.id)),
            ):
                AccessControl.objects.create(
                    team=self.team,
                    resource=resource,
                    resource_id=resource_id,
                    access_level="none",
                    organization_member=self.organization_membership,
                )
        user = self.user if with_user else None
        access = UserAccessControl(user=self.user, team=self.team) if with_user else None

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda key, *args, **kwargs: key == "hogql-warehouse-access-control",
        ):
            lean = denied_table_names(self.team, user, access)
            built = Database.create_for(team=self.team, user=user)._denied_tables

        assert lean == built
        assert {name for name in lean if not name.startswith("system.")} == expected_warehouse_denials
