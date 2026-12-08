import uuid
from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest

from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Team
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action
from products.data_warehouse.backend.facade.models import ExternalDataSourceRevenueAnalyticsConfig
from products.warehouse_sources.backend.facade import api, contracts, hogql, hooks, sources, temporal
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.presentation.views.external_data_source.source_setup import (
    ExternalDataSourceSerializers,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import advance_query_folder_pointer


class TestWarehouseSourcesFacade(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
            prefix="stripe_",
        )
        self.table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="my_table",
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="https://bucket/x/*",
            external_data_source=self.source,
        )
        self.schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=self.source,
            name="users",
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            table=self.table,
        )

    def test_get_source_maps_to_contract(self) -> None:
        result = api.get_source(self.source.id, self.team.pk)
        assert isinstance(result, contracts.ExternalDataSource)
        assert result.id == self.source.id
        assert result.team_id == self.team.pk
        assert result.source_type == "Postgres"
        assert result.prefix == "stripe_"
        assert result.status == "Completed"
        # derived properties carried through the mapper unchanged
        assert result.is_direct_query == self.source.is_direct_query
        assert result.direct_engine == self.source.direct_engine

    def test_list_sources_excludes_deleted_by_default(self) -> None:
        deleted = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Stripe",
            deleted=True,
        )
        assert self.source.id in {s.id for s in api.list_sources(self.team.pk)}
        assert deleted.id not in {s.id for s in api.list_sources(self.team.pk)}
        assert deleted.id in {s.id for s in api.list_sources(self.team.pk, include_deleted=True)}

    def test_list_source_health_reports_the_newest_completed_run(self) -> None:
        ExternalDataJob.objects.create(team_id=self.team.pk, pipeline=self.source, status="Completed")
        newest = ExternalDataJob.objects.create(team_id=self.team.pk, pipeline=self.source, status="Completed")
        ExternalDataJob.objects.create(team_id=self.team.pk, pipeline=self.source, status="Running")
        SourceInputsStore.assign(self.source, {"host": "db.example.com", "user": "app", "password": "fake-password"})
        self.source.save()
        self.schema.latest_error = "permission denied for table users (password fake-password)"
        self.schema.save()
        unreadable = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Stripe",
            job_inputs="not json",
        )
        ExternalDataSchema.objects.create(
            team_id=self.team.pk, source=unreadable, name="charges", latest_error="request failed: api_key=sk_test_1234"
        )

        results = api.list_source_health(self.team.pk)

        assert [(r.source_type, r.latest_error) for r in results] == [
            ("Postgres", "permission denied for table users (password ***)"),
            ("Stripe", api.UNMASKABLE_SOURCE_ERROR),
        ]
        assert results[0].last_run_at == newest.created_at

    @parameterized.expand(
        [
            ("all_completed", [(ExternalDataSchema.Status.COMPLETED, True)], "Completed"),
            (
                "one_running",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.RUNNING, True)],
                "Running",
            ),
            (
                "one_failed",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.FAILED, True)],
                "Failed",
            ),
            (
                "failed_but_disabled",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.FAILED, False)],
                "Completed",
            ),
            (
                "billing_limit_reached",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.BILLING_LIMIT_REACHED, True)],
                "Billing limits",
            ),
            (
                "one_paused",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.PAUSED, True)],
                "Paused",
            ),
            ("no_schema_state", [(None, True)], "Running"),
            # A disabled table keeps the state it stopped in, and that must not leak into the source.
            (
                "running_but_disabled",
                [(ExternalDataSchema.Status.COMPLETED, True), (ExternalDataSchema.Status.RUNNING, False)],
                "Completed",
            ),
            ("all_disabled", [(ExternalDataSchema.Status.COMPLETED, False)], "Paused"),
        ]
    )
    def test_list_source_health_status_matches_source_list(
        self, _name: str, schema_states: list[tuple[str | None, bool]], expected: str
    ) -> None:
        self.source.status = "Running"
        self.source.save()
        self.schema.delete()
        for index, (status, should_sync) in enumerate(schema_states):
            ExternalDataSchema.objects.create(
                team_id=self.team.pk,
                source=self.source,
                name=f"schema_{index}",
                should_sync=should_sync,
                status=status,
                latest_error=None if should_sync else "old error",
            )

        [health] = api.list_source_health(self.team.pk)
        serializer = ExternalDataSourceSerializers(context={"get_team": lambda: self.team})

        assert health.status == expected
        assert serializer.get_status(self.source) == expected
        # Only the disabled tables carry an error, so neither reader reports one.
        assert health.latest_error is None
        assert serializer.get_latest_error(self.source) is None

    def test_list_source_health_error_matches_source_list(self) -> None:
        # The profile picks the newest error in SQL and the API in Python; both must name the same one.
        self.schema.delete()
        older = timezone.now() - timedelta(hours=2)
        for name, error, updated_at in (("older", "older error", older), ("newer", "newer error", timezone.now())):
            schema = ExternalDataSchema.objects.create(
                team_id=self.team.pk,
                source=self.source,
                name=name,
                should_sync=True,
                status=ExternalDataSchema.Status.FAILED,
                latest_error=error,
            )
            ExternalDataSchema.objects.filter(pk=schema.pk).update(updated_at=updated_at)

        [health] = api.list_source_health(self.team.pk)
        serializer = ExternalDataSourceSerializers(context={"get_team": lambda: self.team})

        assert health.latest_error == "newer error"
        assert serializer.get_latest_error(self.source) == "newer error"

    def test_list_revenue_sources_maps_settings_schemas_and_tables(self) -> None:
        other_source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
            prefix="other_",
        )
        other_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="other_table",
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="https://bucket/other/*",
            external_data_source=other_source,
        )
        ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=other_source,
            name="orders",
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            table=other_table,
        )

        with self.assertNumQueries(2):
            results = api.list_revenue_sources(self.team.pk, source_types=["Postgres"])

        assert {source.id: source for source in results} == {
            self.source.id: contracts.RevenueSource(
                id=self.source.id,
                source_type="Postgres",
                prefix="stripe_",
                enabled=False,
                include_invoiceless_charges=True,
                schemas=(
                    contracts.RevenueSourceSchema(
                        name="users",
                        table=contracts.RevenueSourceTable(id=self.table.id, name="my_table"),
                    ),
                ),
            ),
            other_source.id: contracts.RevenueSource(
                id=other_source.id,
                source_type="Postgres",
                prefix="other_",
                enabled=False,
                include_invoiceless_charges=True,
                schemas=(
                    contracts.RevenueSourceSchema(
                        name="orders",
                        table=contracts.RevenueSourceTable(id=other_table.id, name="other_table"),
                    ),
                ),
            ),
        }

    def test_list_revenue_sources_enforces_team_isolation(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")

        assert api.list_revenue_sources(other_team.pk) == []

    def test_list_revenue_sources_does_not_create_missing_settings(self) -> None:
        ExternalDataSourceRevenueAnalyticsConfig.objects.filter(external_data_source=self.source).delete()

        results = api.list_revenue_sources(self.team.pk, source_types=["Postgres"])

        assert results[0].enabled is False
        assert not ExternalDataSourceRevenueAnalyticsConfig.objects.filter(external_data_source=self.source).exists()

    def test_list_revenue_source_settings_can_include_deleted_sources(self) -> None:
        self.source.deleted = True
        self.source.save(update_fields=["deleted"])

        with self.assertNumQueries(1):
            results = api.list_revenue_source_settings(
                self.team.pk,
                include_deleted=True,
                source_ids=[self.source.id],
            )

        assert results == [
            contracts.RevenueSourceSettings(
                id=self.source.id,
                source_type="Postgres",
                prefix="stripe_",
                deleted=True,
                enabled=False,
            )
        ]

    def test_get_schema_maps_fields_and_source_type(self) -> None:
        result = api.get_schema(self.schema.id, self.team.pk)
        assert isinstance(result, contracts.ExternalDataSchema)
        assert result.id == self.schema.id
        assert result.name == "users"
        assert result.should_sync is True
        assert result.source_id == self.source.id
        assert result.table_id == self.table.id
        # source_type is traversed from the related source
        assert result.source_type == "Postgres"
        assert result.normalized_name == self.schema.normalized_name

    def test_list_schemas_for_source(self) -> None:
        results = api.list_schemas_for_source(self.source.id, self.team.pk)
        assert [r.id for r in results] == [self.schema.id]

    @parameterized.expand(
        [
            ("a repo-qualified schema", "Acme/Widgets.issues", "", {}, {"acme/widgets"}),
            (
                "a bare schema on a single-repository source",
                "issues",
                "https://github.com/Acme/Widgets",
                {},
                {"acme/widgets"},
            ),
            ("another endpoint", "acme/widgets.pull_requests", "", {}, set()),
            ("a schema that stopped syncing", "acme/widgets.issues", "", {"should_sync": False}, set()),
            ("a deleted schema", "acme/widgets.issues", "", {"deleted": True}, set()),
        ]
    )
    def test_github_repositories_syncing(self, _name, schema_name, repository, schema_fields, expected) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Running",
            source_type="Github",
            job_inputs={"repository": repository},
        )
        ExternalDataSchema.objects.create(
            team_id=self.team.pk, source=source, name=schema_name, **{"should_sync": True, **schema_fields}
        )

        assert api.github_repositories_syncing(self.team.pk, "issues") == expected

    @parameterized.expand(["active", "deleted_schema", "deleted_source", "deleted_table", "other_team", "direct"])
    def test_list_imported_schema_snapshots_filters_unavailable_imports(self, state: str) -> None:
        self.table.queryable_folder = "queryable_2026_01_01"
        self.table.deleted = state == "deleted_table"
        self.table.save()
        self.source.deleted = state == "deleted_source"
        if state == "direct":
            self.source.access_method = "direct"
        self.source.save()
        self.schema.deleted = state == "deleted_schema"
        self.schema.save()
        results = api.list_imported_schema_snapshots(self.team.pk + (1 if state == "other_team" else 0))
        assert results == (
            [contracts.ImportedSchemaSnapshot(schema_id=self.schema.id, queryable_folder=self.table.queryable_folder)]
            if state == "active"
            else []
        )

    def _publish(self, folder: str, *, job_id: str, at: datetime) -> None:
        previous_folder = self.table.queryable_folder
        self.table.queryable_folder = folder
        self.table.save()
        config = dict(self.schema.sync_type_config or {})
        advance_query_folder_pointer(
            config, previous_folder=previous_folder, queryable_folder=folder, job_id=job_id, now=at
        )
        self.schema.sync_type_config = config
        self.schema.save()

    def _version(self) -> str | None:
        return api.published_data_versions(self.team.pk, [self.table.id]).get(self.table.id)

    def test_published_data_version_moves_on_a_publish_and_not_on_a_run_that_published_nothing(self) -> None:
        synced_at = datetime(2026, 8, 1, tzinfo=UTC)
        ExternalDataSchema.objects.filter(id=self.schema.id).update(
            initial_sync_complete=True, last_synced_at=synced_at
        )
        self.schema.refresh_from_db()
        self._publish("my_table__query_a", job_id="job-1", at=synced_at)
        first = self._version()

        ExternalDataSchema.objects.filter(id=self.schema.id).update(last_synced_at=synced_at + timedelta(hours=1))
        assert self._version() == first

        # The slots repeat, so the table points at the first folder again after three publishes.
        for number, slot in enumerate(("b", "c", "a"), start=2):
            self.schema.refresh_from_db()
            self._publish(f"my_table__query_{slot}", job_id=f"job-{number}", at=synced_at + timedelta(hours=number))
        assert self._version() not in (None, first)

    def test_published_data_version_moves_on_a_publish_that_was_not_recorded(self) -> None:
        synced_at = datetime(2026, 8, 1, tzinfo=UTC)
        ExternalDataSchema.objects.filter(id=self.schema.id).update(
            initial_sync_complete=True, last_synced_at=synced_at
        )
        self.schema.refresh_from_db()
        self._publish("my_table__query_a", job_id="job-1", at=synced_at)
        first = self._version()

        # Later publishes cycled back to the same slot, and none of their records was written.
        DataWarehouseTable.objects.filter(id=self.table.id).update(row_count=12, size_in_s3_mib=3.5)

        assert self._version() not in (None, first)

    def test_published_data_version_follows_the_last_sync_when_no_publish_is_on_record(self) -> None:
        synced_at = datetime(2026, 8, 1, tzinfo=UTC)
        ExternalDataSchema.objects.filter(id=self.schema.id).update(
            initial_sync_complete=True, last_synced_at=synced_at
        )
        first = self._version()

        ExternalDataSchema.objects.filter(id=self.schema.id).update(last_synced_at=synced_at + timedelta(hours=1))

        assert first is not None
        assert self._version() not in (None, first)

    @parameterized.expand(
        [
            ("first_load_or_reset_in_progress", {"initial_sync_complete": False}, False),
            ("never_synced", {"last_synced_at": None}, False),
            ("schema_deleted", {"deleted": True}, False),
            ("second_schema_writes_the_table", {}, True),
        ]
    )
    def test_a_table_no_single_finished_sync_describes_has_no_published_data_version(
        self, _name: str, schema_fields: dict, second_schema: bool
    ) -> None:
        fields = {"initial_sync_complete": True, "last_synced_at": datetime(2026, 8, 1, tzinfo=UTC), **schema_fields}
        ExternalDataSchema.objects.filter(id=self.schema.id).update(**fields)
        if second_schema:
            ExternalDataSchema.objects.create(
                team_id=self.team.pk, source=self.source, name="users_again", table=self.table, **fields
            )

        assert self._version() is None

    def test_get_table_maps_to_contract(self) -> None:
        result = api.get_table(self.table.id, self.team.pk)
        assert isinstance(result, contracts.DataWarehouseTable)
        assert result.name == "my_table"
        assert result.external_data_source_id == self.source.id

    @parameterized.expand(
        [
            ("legacy_viewer", False, "viewer"),
            ("legacy_editor", False, "editor"),
            ("most_specific_viewer", True, "viewer"),
            ("most_specific_editor", True, "editor"),
        ]
    )
    def test_allowed_table_ids_preserves_object_and_source_grants(
        self, _name: str, most_specific: bool, required_level: AccessControlLevel
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.uses_most_specific_access_resolution = most_specific
        self.organization.save(update_fields=["available_product_features", "uses_most_specific_access_resolution"])
        member = self._create_user("member@example.com")
        membership = OrganizationMembership.objects.get(user=member, organization=self.organization)
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="none")
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(self.source.id),
            organization_member=membership,
            access_level="viewer",
        )
        granted = DataWarehouseTable.objects.create(team=self.team, name="granted", format="Parquet")
        overridden = DataWarehouseTable.objects.create(
            team=self.team, name="overridden", format="Parquet", external_data_source=self.source
        )
        ungranted = DataWarehouseTable.objects.create(team=self.team, name="ungranted", format="Parquet")
        owned = DataWarehouseTable.objects.create(team=self.team, name="owned", format="Parquet", created_by=member)
        DataWarehouseTable.objects.create(
            team=self.team, name="deleted", format="Parquet", created_by=member, deleted=True
        )
        other_team = Team.objects.create(organization=self.organization, name="other")
        DataWarehouseTable.objects.create(team=other_team, name="other", format="Parquet", created_by=member)
        for table, level in [(granted, "editor"), (overridden, "none")]:
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_table",
                resource_id=str(table.id),
                organization_member=membership,
                access_level=level,
            )

        access = UserAccessControl(member, team=self.team)
        subject = Subject(user_id=member.id)
        action = Action.VIEW if required_level == "viewer" else Action.EDIT
        expected = frozenset({granted.id, owned.id} | ({self.table.id} if required_level == "viewer" else set()))
        assert api.allowed_table_ids(self.team.id, access, required_level=required_level) == expected
        assert api.allowed_table_ids_for(self.team.id, subject, action=action) == expected
        assert api.allowed_table_ids_for(
            self.team.id, subject, action=action, ids=[granted.id, ungranted.id]
        ) == frozenset({granted.id})
        with self.assertNumQueries(0):
            assert api.allowed_table_ids(self.team.id, access, required_level=required_level) == expected

        # Without resource access every table is a candidate, soft-deleted ones included.
        assert api.denied_table_ids(self.team.id, access) == frozenset({overridden.id, ungranted.id})

        narrowed = api.allowed_table_ids(
            self.team.id, access, required_level=required_level, ids=[granted.id, ungranted.id]
        )
        assert narrowed == frozenset({granted.id})
        with self.assertNumQueries(0):
            assert api.allowed_table_ids(self.team.id, access, required_level=required_level, ids=[]) == frozenset()

        membership.level = OrganizationMembership.Level.ADMIN
        membership.save(update_fields=["level"])
        admin = UserAccessControl(member, team=self.team)
        everything = frozenset({self.table.id, granted.id, overridden.id, ungranted.id, owned.id})
        assert api.allowed_table_ids(self.team.id, admin, required_level=required_level) == everything
        assert api.allowed_table_ids_for(self.team.id, subject, action=action) == everything

    @parameterized.expand([("legacy", False), ("most_specific", True)])
    def test_denied_table_ids_resolves_rule_named_tables_through_their_source(
        self, _name: str, most_specific: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.uses_most_specific_access_resolution = most_specific
        self.organization.save(update_fields=["available_product_features", "uses_most_specific_access_resolution"])
        member = self._create_user("member@example.com")
        membership = OrganizationMembership.objects.get(user=member, organization=self.organization)
        access = UserAccessControl(member, team=self.team)
        assert api.denied_table_ids(self.team.id, access) == frozenset()

        granted = DataWarehouseTable.objects.create(
            team=self.team, name="granted", format="Parquet", external_data_source=self.source
        )
        deleted = DataWarehouseTable.objects.create(
            team=self.team, name="deleted", format="Parquet", external_data_source=self.source, deleted=True
        )
        denied = DataWarehouseTable.objects.create(team=self.team, name="denied", format="Parquet")
        DataWarehouseTable.objects.create(team=self.team, name="untouched", format="Parquet")
        for resource, resource_id, level in [
            ("external_data_source", self.source.id, "none"),
            ("warehouse_table", granted.id, "viewer"),
            ("warehouse_table", denied.id, "none"),
        ]:
            AccessControl.objects.create(
                team=self.team,
                resource=resource,
                resource_id=str(resource_id),
                organization_member=membership,
                access_level=level,
            )

        access = UserAccessControl(member, team=self.team)
        assert api.denied_table_ids(self.team.id, access) == frozenset({self.table.id, deleted.id, denied.id})

    def test_list_jobs_for_source_carries_source_fields(self) -> None:
        job = ExternalDataJob.objects.create(
            team_id=self.team.pk,
            pipeline=self.source,
            schema=self.schema,
            status="Completed",
            schema_snapshot={},
            rows_synced=10,
        )
        results = api.list_jobs_for_source(self.source.id, self.team.pk)
        assert [r.id for r in results] == [job.id]
        assert results[0].rows_synced == 10
        assert results[0].source_type == "Postgres"
        assert results[0].source_prefix == "stripe_"

    @parameterized.expand(
        [
            ("within_the_limit", 2, 2),
            ("above_the_cap", api.MAX_JOBS_PER_SOURCE + 1, api.MAX_JOBS_PER_SOURCE),
            ("zero", 0, 1),
        ]
    )
    def test_list_jobs_for_source_returns_the_newest_within_the_limit(
        self, _name: str, limit: int, expected_count: int
    ) -> None:
        total = api.MAX_JOBS_PER_SOURCE + 1
        jobs = ExternalDataJob.objects.bulk_create(
            ExternalDataJob(
                team_id=self.team.pk,
                pipeline=self.source,
                schema=self.schema,
                status="Completed",
                schema_snapshot={},
                rows_synced=n,
            )
            for n in range(1, total + 1)
        )
        base = timezone.now() - timedelta(days=1)
        for job in jobs:
            job.created_at = base + timedelta(seconds=job.rows_synced or 0)
        ExternalDataJob.objects.bulk_update(jobs, ["created_at"])

        results = api.list_jobs_for_source(self.source.id, self.team.pk, limit=limit)

        assert [r.rows_synced for r in results] == list(range(total, total - expected_count, -1))

    def test_facade_enforces_team_isolation(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        with self.assertRaises(ExternalDataSource.DoesNotExist):
            api.get_source(self.source.id, other_team.pk)
        ExternalDataSchema.objects.filter(id=self.schema.id).update(
            initial_sync_complete=True, last_synced_at=datetime(2026, 8, 1, tzinfo=UTC)
        )
        assert api.published_data_versions(other_team.pk, [self.table.id]) == {}


def test_hogql_reexports_are_the_model_classes() -> None:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource as _Source
    from products.warehouse_sources.backend.models.table import DataWarehouseTable as _Table

    assert hogql.ExternalDataSource is _Source
    assert hogql.DataWarehouseTable is _Table
    assert callable(hogql.get_view_or_table_by_name)


def test_wiring_reexports_resolve() -> None:
    assert callable(hooks.register_revenue_view_sync)
    assert callable(hooks.register_emit_signals_gate)
    assert hooks.EmitSignalsActivityInputs is not None
    assert temporal.ACTIVITIES is not None and temporal.WORKFLOWS is not None
    assert isinstance(sources.CHARGE_RESOURCE_NAME, str)
    assert sources.NamingConvention is not None


_PAT_INPUTS = {"auth_method": {"selection": "pat", "personal_access_token": "t0ken"}}


class TestGitHubSourceCredential(BaseTest):
    def _source(self, job_inputs: dict, **overrides) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=overrides.pop("team_id", self.team.pk),
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type=overrides.pop("source_type", ExternalDataSourceType.GITHUB),
            job_inputs=job_inputs,
            **overrides,
        )

    @parameterized.expand(
        [
            ("a_personal_access_token", _PAT_INPUTS, contracts.GitHubSourceCredential(personal_access_token="t0ken")),
            ("a_pat_selection_with_no_token", {"auth_method": {"selection": "pat"}}, None),
            (
                "an_oauth_integration",
                {"auth_method": {"selection": "oauth", "github_integration_id": 7}},
                contracts.GitHubSourceCredential(integration_id=7),
            ),
            ("an_oauth_selection_with_no_integration", {"auth_method": {"selection": "oauth"}}, None),
            ("a_config_that_does_not_parse", {"auth_method": "oauth"}, None),
        ]
    )
    def test_the_auth_method_decides_the_credential(
        self, _name: str, job_inputs: dict, expected: contracts.GitHubSourceCredential | None
    ) -> None:
        # A half-configured source is a normal state, and the consumer falls back on no credential,
        # so every unusable auth method has to answer None rather than raise.
        source = self._source(job_inputs)

        assert api.github_source_credential(team_id=self.team.pk, source_id=str(source.id)) == expected

    @parameterized.expand(
        [
            ("a_deleted_source", {"deleted": True}),
            ("a_source_of_another_type", {"source_type": "Stripe"}),
        ]
    )
    def test_a_source_that_syncs_no_github_repository_yields_no_credential(self, _name: str, overrides: dict) -> None:
        source = self._source(_PAT_INPUTS, **overrides)

        assert api.github_source_credential(team_id=self.team.pk, source_id=str(source.id)) is None

    def test_another_teams_source_yields_no_credential(self) -> None:
        # The id travels from a resolve the caller made, so a stale or crafted value must not hand
        # a team the credential of a source it cannot see.
        other_team = Team.objects.create(organization=self.organization, name="other")
        source = self._source(_PAT_INPUTS)

        assert api.github_source_credential(team_id=other_team.pk, source_id=str(source.id)) is None

    @parameterized.expand([("an_id_that_is_gone", str(uuid.uuid4())), ("an_id_that_is_no_uuid", "not-a-uuid")])
    def test_an_id_that_names_no_source_yields_no_credential(self, _name: str, source_id: str) -> None:
        self._source(_PAT_INPUTS)

        assert api.github_source_credential(team_id=self.team.pk, source_id=source_id) is None
