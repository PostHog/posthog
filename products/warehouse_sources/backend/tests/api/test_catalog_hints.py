import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework import status
from rest_framework.views import APIView

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, Team, User
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.models.access_control import AccessControl
from products.warehouse_sources.backend.logic.catalog_hints import (
    DescriptionHint,
    HintsRefused,
    SourceTable,
    refusals,
    save_description_hints,
)
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.presentation.views.external_data_source.catalog_hints import (
    CATALOG_HINTS_FLAG,
    CatalogHintsSourceThrottle,
)

TABLES = {
    "public.orders": SourceTable(name="public.orders", columns=frozenset({"id", "status", "amount"})),
    "public.events_raw": SourceTable(name="public.events_raw", columns=None),
}


def _hint(
    table_name: str = "public.orders",
    column_name: str = "status",
    description: str = "1 is paid.",
) -> DescriptionHint:
    return DescriptionHint(table_name=table_name, column_name=column_name, description=description)


# Built at runtime so that no credential-shaped literal sits in the repository.
FAKE_SECRETS = [
    "phx_" + "a" * 24,
    "ghp_" + "b" * 30,
    "AKIA" + "C" * 16,
    "sk_" + "live_" + "d" * 24,
    "xoxb-" + "1" * 12,
    "-----BEGIN RSA " + "PRIVATE KEY-----",
    "eyJ" + "e" * 10 + ".eyJ" + "f" * 10 + "." + "g" * 10,
    "postgres://app:" + "hunter2" + "@db.example.com/prod",
    "postgres://:" + "hunter2" + "@db.example.com/prod",
    "sk-" + "proj-" + "h" * 24,
    "AIza" + "i" * 35,
    "password=" + "j" * 16,
    "SECRET_KEY = '" + "k" * 50 + "'",
    "secret_key_base: " + "l" * 64,
    "django-" + "insecure-" + "m" * 40,
    "glpat-" + "n" * 24,
    '{"api_key": "' + "o" * 32 + '"}',
    "{'client_secret': '" + "p" * 32 + "'}",
    '{\\"api_key\\": \\"' + "q" * 32 + '\\"}',
    'DB_PASSWORD = "' + "p@ss!w0rd" + '"',
    "Authorization: " + "Basic " + "dXNlcjpwYXNzd29yZA==",
    "DefaultEndpointsProtocol=https;AccountName=app;AccountKey=" + "s" * 40 + ";",
    "headers: {'Authorization': '" + "Bearer " + "r" * 20 + "'}",
]


@pytest.mark.parametrize(
    "hint, refused",
    [
        pytest.param(_hint(), False, id="known column"),
        pytest.param(_hint(column_name=""), False, id="whole table"),
        pytest.param(_hint(table_name="public.invented"), True, id="unknown table"),
        pytest.param(_hint(column_name="invented"), True, id="unknown column"),
        pytest.param(_hint(table_name="public.events_raw", column_name="anything"), False, id="columns not listed yet"),
        pytest.param(
            _hint(description="Amounts in cents. Stripe sk_live keys are not stored here."), False, id="prose"
        ),
        *[
            pytest.param(_hint(description=f"Value: {secret}"), True, id=f"secret {secret[:4]}")
            for secret in FAKE_SECRETS
        ],
        pytest.param(_hint(description="token: refreshed hourly"), False, id="short value after a secret word"),
        pytest.param(
            _hint(description="Authorization: Bearer tokens expire after an hour."),
            False,
            id="prose about authorization",
        ),
        pytest.param(
            _hint(description='Validation: password: "at least 8 characters"'),
            False,
            id="quoted phrase after a secret word",
        ),
        pytest.param(_hint(description="See key_" + FAKE_SECRETS[0]), True, id="secret after an underscore"),
        pytest.param(
            _hint(table_name="public.events_raw", column_name=FAKE_SECRETS[0]), True, id="secret as a column name"
        ),
        pytest.param(_hint(table_name="public.events_raw", column_name=" \t"), True, id="blank column name"),
    ],
)
def test_refusals(hint: DescriptionHint, refused: bool) -> None:
    assert (0 in refusals([hint], TABLES)) is refused


@pytest.mark.parametrize("second_name", ["public.orders", "orders"])
def test_refusals_refuse_a_second_hint_for_the_same_column(second_name: str) -> None:
    tables = {**TABLES, "orders": TABLES["public.orders"]}
    hints = [_hint(), _hint(table_name=second_name, description="2 is refunded.")]

    assert list(refusals(hints, tables)) == [1]


def test_a_refusal_never_repeats_a_credential() -> None:
    secret = FAKE_SECRETS[1]

    reasons = refusals([_hint(column_name=secret), _hint(table_name=secret)], TABLES)

    assert len(reasons) == 2
    assert not any(secret in reason for reason in reasons.values())


def _enable_catalog_hints(test: APIBaseTest) -> None:
    flag = patch("posthoganalytics.feature_enabled", side_effect=lambda key, *args, **kwargs: key == CATALOG_HINTS_FLAG)
    flag.start()
    test.addCleanup(flag.stop)


class TestCatalogHintsEndpoint(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _enable_catalog_hints(self)
        self.source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
        )
        ExternalDataSchema.objects.create(
            name="public.orders",
            team_id=self.team.pk,
            source=self.source,
            sync_type_config={"schema_metadata": {"columns": [{"name": "status", "data_type": "integer"}]}},
        )
        ExternalDataSchema.objects.create(
            name="customers",
            team_id=self.team.pk,
            source=self.source,
            sync_type_config={"schema_metadata": {"source_schema": "public", "source_table_name": "customers"}},
        )

    def _post(self, descriptions: list[dict]) -> dict:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/external_data_sources/{self.source.pk}/catalog_hints/",
            {"descriptions": descriptions},
            format="json",
        )
        return {"status": response.status_code, "body": response.json()}

    def _stored(self) -> list[dict[str, str]]:
        return [
            {"table_name": hint.table_name, "column_name": hint.column_name, "description": hint.description}
            for hint in WarehouseCatalogHint.objects.for_team(self.team.pk)
        ]

    def test_a_later_hint_replaces_the_earlier_one_for_the_same_column(self) -> None:
        first = {
            "table_name": "public.orders",
            "column_name": "status",
            "description": "1 is paid.",
        }
        second = {**first, "description": "1 is paid, 2 is refunded."}

        assert self._post([first])["status"] == status.HTTP_200_OK
        WarehouseCatalogHint.objects.for_team(self.team.pk).update(status="applied")
        self.client.force_login(User.objects.create_and_join(self.organization, "second@example.com", "testtest"))
        result = self._post([second])

        assert result == {"status": status.HTTP_200_OK, "body": {"saved": 1}}
        assert self._stored() == [
            {"table_name": "public.orders", "column_name": "status", "description": "1 is paid, 2 is refunded."}
        ]
        stored = WarehouseCatalogHint.objects.for_team(self.team.pk).get()
        assert (stored.status, stored.created_by_id) == ("pending", self.user.id)

    def test_a_hint_for_a_table_that_already_synced_shows_at_once(self) -> None:
        orders, customers = (
            ExternalDataSchema.objects.get(team=self.team, name=name) for name in ("public.orders", "customers")
        )
        for schema, synced in ((orders, True), (customers, False)):
            schema.table = DataWarehouseTable.objects.create(
                name=f"postgres_{schema.name.rsplit('.', 1)[-1]}",
                format="Parquet",
                team=self.team,
                url_pattern="https://bucket.s3/data/*",
                external_data_source=self.source,
                columns={"status": {"clickhouse": "Nullable(String)"}},
            )
            schema.initial_sync_complete = synced
            schema.save()

        self._post(
            [
                {"table_name": "public.orders", "column_name": "status", "description": "1 is paid."},
                {"table_name": "customers", "column_name": "status", "description": "Waits for the first sync."},
            ]
        )

        shown = WarehouseColumnAnnotation.objects.for_team(self.team.pk).values_list("description", flat=True)
        assert list(shown) == ["1 is paid."]

    def test_a_refused_batch_stores_nothing_and_names_every_refused_hint(self) -> None:
        valid = {
            "table_name": "public.orders",
            "column_name": "status",
            "description": "1 is paid.",
        }

        result = self._post(
            [
                valid,
                {**valid, "table_name": "public.invented"},
                {**valid, "column_name": "", "description": "Token " + "ghp_" + "b" * 30},
            ]
        )

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert "descriptions[1]" in result["body"]["detail"]
        assert "descriptions[2]" in result["body"]["detail"]
        assert self._stored() == []

    def test_a_malformed_batch_names_every_bad_hint(self) -> None:
        valid = {"table_name": "public.orders", "description": "Orders."}

        result = self._post([valid, {"table_name": "public.orders"}, {**valid, "description": "x" * 501}])

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert "descriptions[1]: description: This field is required." in result["body"]["detail"]
        assert "descriptions[2]: description: " in result["body"]["detail"]
        assert self._stored() == []

    def test_a_schema_qualified_name_is_stored_under_the_stored_table_name(self) -> None:
        hint = {"table_name": "public.customers", "description": "People who pay."}

        assert self._post([hint])["status"] == status.HTTP_200_OK
        assert self._stored() == [{"table_name": "customers", "column_name": "", "description": "People who pay."}]

    def test_a_batch_over_the_per_source_cap_stores_nothing(self) -> None:
        hints = [
            {"table_name": "public.orders", "column_name": column, "description": "x"} for column in ("", "status")
        ]

        with patch("products.warehouse_sources.backend.logic.catalog_hints.MAX_HINTS_PER_SOURCE", 1):
            result = self._post(hints)

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert self._stored() == []

    def test_a_source_at_the_cap_can_still_replace_a_description(self) -> None:
        hint = {"table_name": "public.orders", "column_name": "status", "description": "1 is paid."}
        assert self._post([hint])["status"] == status.HTTP_200_OK

        with patch("products.warehouse_sources.backend.logic.catalog_hints.MAX_HINTS_PER_SOURCE", 1):
            result = self._post([{**hint, "description": "1 is paid, 2 is refunded."}])

        assert result == {"status": status.HTTP_200_OK, "body": {"saved": 1}}

    def test_the_descriptions_of_a_deleted_table_leave_room(self) -> None:
        assert self._post([{"table_name": "customers", "description": "People who pay."}])["status"] == 200
        ExternalDataSchema.objects.filter(name="customers").update(deleted=True)

        with patch("products.warehouse_sources.backend.logic.catalog_hints.MAX_HINTS_PER_SOURCE", 1):
            result = self._post([{"table_name": "public.orders", "description": "Orders."}])

        assert result["status"] == status.HTTP_200_OK
        assert [hint["table_name"] for hint in self._stored()] == ["public.orders"]

    def test_a_table_that_the_access_check_did_not_see_is_refused(self) -> None:
        hints = [_hint(table_name="public.orders", column_name="")]

        with pytest.raises(HintsRefused):
            save_description_hints(
                team_id=self.team.pk, source_id=self.source.id, hints=hints, user=self.user, checked_tables=set()
            )

        assert self._stored() == []

    def test_the_endpoint_is_off_without_the_flag(self) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=False):
            result = self._post([{"table_name": "public.orders", "description": "Orders."}])

        assert result["status"] == status.HTTP_404_NOT_FOUND
        assert self._stored() == []

    def test_hints_saved_from_an_environment_are_read_through_its_project(self) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team, name="Staging"
        )
        source = ExternalDataSource.objects.create(
            team_id=environment.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
        )
        ExternalDataSchema.objects.create(name="orders", team_id=environment.pk, source=source)

        save_description_hints(
            team_id=environment.pk,
            source_id=source.id,
            hints=[_hint(table_name="orders", column_name="")],
            user=self.user,
        )

        assert WarehouseCatalogHint.objects.for_team(environment.pk).filter(source=source).count() == 1

    @parameterized.expand(
        [
            ("source scope only", ["external_data_source:write"], status.HTTP_403_FORBIDDEN),
            ("source and table scopes", ["external_data_source:write", "warehouse_table:write"], status.HTTP_200_OK),
        ]
    )
    def test_a_key_needs_the_table_write_scope(self, _name: str, scopes: list[str], expected: int) -> None:
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(user=self.user, label="hints", secure_value=hash_key_value(key), scopes=scopes)
        self.client.force_authenticate(None)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/external_data_sources/{self.source.pk}/catalog_hints/",
            {"descriptions": [{"table_name": "public.orders", "description": "Orders."}]},
            format="json",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected, response.content


def test_throttle_buckets_ignore_id_spelling_and_belong_to_the_project() -> None:
    throttle = CatalogHintsSourceThrottle()
    source_id = uuid.uuid4()

    def key(pk: str, team_id: int) -> str | None:
        return throttle.get_cache_key(MagicMock(), cast(APIView, SimpleNamespace(kwargs={"pk": pk}, team_id=team_id)))

    assert key(str(source_id).upper(), 1) == key(source_id.hex, 1)
    assert key(str(source_id), 1) != key(str(source_id), 2)
    assert key("not-a-uuid", 1) is None


@pytest.mark.ee
class TestCatalogHintsTableAccess(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        _enable_catalog_hints(self)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
        )
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        self.table = DataWarehouseTable.objects.create(
            name="postgres_payroll",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=self.source,
        )
        ExternalDataSchema.objects.create(name="payroll", team_id=self.team.pk, source=self.source, table=self.table)

    def test_a_table_locked_below_editor_refuses_the_batch(self) -> None:
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.table.id),
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )
        self.client.force_login(member)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/external_data_sources/{self.source.pk}/catalog_hints/",
            {"descriptions": [{"table_name": "payroll", "description": "Net pay."}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not WarehouseCatalogHint.objects.for_team(self.team.pk).exists()

    def test_a_name_in_another_schema_is_an_unknown_table_and_not_a_locked_one(self) -> None:
        ExternalDataSchema.objects.filter(name="payroll").update(
            sync_type_config={"schema_metadata": {"source_schema": "public", "source_table_name": "payroll"}}
        )
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.table.id),
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )
        self.client.force_login(member)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/external_data_sources/{self.source.pk}/catalog_hints/",
            {"descriptions": [{"table_name": "other.payroll", "description": "Net pay."}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_a_refused_member_does_not_use_up_the_source_limit(self) -> None:
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.table.id),
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )

        def post_as(user: User) -> int:
            self.client.force_login(user)
            return self.client.post(
                f"/api/projects/{self.team.pk}/external_data_sources/{self.source.pk}/catalog_hints/",
                {"descriptions": [{"table_name": "payroll", "description": "Net pay."}]},
                format="json",
            ).status_code

        with patch.object(CatalogHintsSourceThrottle, "rate", "1/hour"):
            statuses = [post_as(member), post_as(self.user), post_as(self.user)]

        assert statuses == [
            status.HTTP_403_FORBIDDEN,
            status.HTTP_200_OK,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]
