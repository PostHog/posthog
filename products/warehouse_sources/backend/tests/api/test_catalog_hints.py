import uuid

import pytest
from posthog.test.base import APIBaseTest

from rest_framework import status

from products.warehouse_sources.backend.logic.catalog_hints import DescriptionHint, refusals
from products.warehouse_sources.backend.models.catalog_hint import WarehouseCatalogHint
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

TABLES: dict[str, frozenset[str] | None] = {
    "public.orders": frozenset({"id", "status", "amount"}),
    "public.events_raw": None,
}


def _hint(
    table_name: str = "public.orders",
    column_name: str = "status",
    description: str = "1 is paid.",
    path: str = "app/models.py",
) -> DescriptionHint:
    return DescriptionHint(
        table_name=table_name,
        column_name=column_name,
        description=description,
        code_path=path,
        code_line=12,
        commit_sha="",
    )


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
        pytest.param(_hint(path="config/" + FAKE_SECRETS[0] + ".py"), True, id="secret in path"),
    ],
)
def test_refusals(hint: DescriptionHint, refused: bool) -> None:
    assert (0 in refusals([hint], TABLES)) is refused


def test_refusals_refuse_a_second_hint_for_the_same_column() -> None:
    assert list(refusals([_hint(), _hint(description="2 is refunded.")], TABLES)) == [1]


class TestCatalogHintsEndpoint(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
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
            "code_path": "a.py",
        }
        second = {**first, "description": "1 is paid, 2 is refunded."}

        assert self._post([first])["status"] == status.HTTP_200_OK
        result = self._post([second])

        assert result == {"status": status.HTTP_200_OK, "body": {"saved": 1}}
        assert self._stored() == [
            {"table_name": "public.orders", "column_name": "status", "description": "1 is paid, 2 is refunded."}
        ]

    def test_a_refused_batch_stores_nothing_and_names_every_refused_hint(self) -> None:
        valid = {
            "table_name": "public.orders",
            "column_name": "status",
            "description": "1 is paid.",
            "code_path": "a.py",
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
