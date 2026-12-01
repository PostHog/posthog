import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache

from parameterized import parameterized
from rest_framework import status
from rest_framework.views import APIView

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.models.access_control import AccessControl
from products.data_catalog.backend.facade.enums import JoinCandidateOrigin, JoinCandidateStatus, JoinCandidateTargetKind
from products.data_catalog.backend.logic.join_candidates import JoinCandidateSpec, refusals
from products.data_catalog.backend.models import JoinCandidate
from products.data_catalog.backend.presentation.views import JoinCandidatesSourceThrottle
from products.warehouse_sources.backend.facade.catalog_hints import SourceTable
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource

APP = uuid.UUID("00000000-0000-0000-0000-00000000000a")
STRIPE = uuid.UUID("00000000-0000-0000-0000-00000000000b")
ELSEWHERE = uuid.UUID("00000000-0000-0000-0000-00000000000c")

_USERS = SourceTable(name="public.users", columns=frozenset({"id", "org_id", "parent_id", "stripe_id", "distinct_id"}))
_ORGS = SourceTable(name="orgs", columns=frozenset({"id"}))
TABLES = {
    APP: {
        "public.users": _USERS,
        "orgs": _ORGS,
        "public.orgs": _ORGS,
        "public.events_raw": SourceTable(name="public.events_raw", columns=None),
    },
    STRIPE: {"customer": SourceTable(name="customer", columns=frozenset({"id", "email"}))},
}


def _orm(**changes: Any) -> JoinCandidateSpec:
    fields: dict[str, Any] = {
        "table_name": "public.users",
        "column_name": "org_id",
        "target_kind": JoinCandidateTargetKind.TABLE,
        "origin": JoinCandidateOrigin.ORM,
        "target_source_id": APP,
        "target_table_name": "orgs",
        "target_column_name": "id",
        **changes,
    }
    return JoinCandidateSpec(**fields)


def _persons(**changes: Any) -> JoinCandidateSpec:
    fields: dict[str, Any] = {
        "table_name": "public.users",
        "column_name": "distinct_id",
        "target_kind": JoinCandidateTargetKind.PERSONS,
        "origin": JoinCandidateOrigin.IDENTIFY,
        **changes,
    }
    return JoinCandidateSpec(**fields)


@pytest.mark.parametrize(
    "candidate, refused",
    [
        pytest.param(_orm(), False, id="orm join in one source"),
        pytest.param(_orm(target_table_name="public.users", target_column_name="id"), False, id="same table"),
        pytest.param(
            _orm(
                column_name="stripe_id",
                origin=JoinCandidateOrigin.VENDOR_ID,
                target_source_id=STRIPE,
                target_table_name="customer",
            ),
            False,
            id="vendor id in another source",
        ),
        pytest.param(_persons(), False, id="persons"),
        pytest.param(_orm(table_name="public.events_raw", column_name="anything"), False, id="columns not listed yet"),
        pytest.param(_orm(table_name="public.invented"), True, id="unknown table"),
        pytest.param(_orm(column_name="invented"), True, id="unknown column"),
        pytest.param(_orm(table_name="public.events_raw", column_name=" \t"), True, id="blank column"),
        pytest.param(_orm(target_source_id=ELSEWHERE), True, id="target source not in the project"),
        pytest.param(_orm(target_source_id=None), True, id="no target source"),
        pytest.param(_orm(target_table_name="invented"), True, id="unknown target table"),
        pytest.param(_orm(target_column_name="invented"), True, id="unknown target column"),
        pytest.param(_orm(target_column_name=""), True, id="no target column"),
        pytest.param(
            _orm(target_table_name="public.users", target_column_name="org_id"), True, id="column joins itself"
        ),
        pytest.param(_orm(origin=JoinCandidateOrigin.IDENTIFY), True, id="identify to a table"),
        pytest.param(_persons(origin=JoinCandidateOrigin.ORM), True, id="persons from an orm relation"),
        pytest.param(_persons(target_table_name="orgs"), True, id="persons with a target table"),
        pytest.param(_persons(target_source_id=APP), True, id="persons with a target source"),
        pytest.param(_persons(target_column_name="id"), True, id="persons with a target column"),
    ],
)
def test_refusals(candidate: JoinCandidateSpec, refused: bool) -> None:
    assert (0 in refusals([candidate], APP, TABLES)) is refused


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(_orm(origin=JoinCandidateOrigin.VENDOR_ID), id="other origin"),
        pytest.param(_orm(target_table_name="public.orgs"), id="other name of the same table"),
    ],
)
def test_refusals_refuse_a_second_candidate_for_the_same_join(second: JoinCandidateSpec) -> None:
    assert list(refusals([_orm(), second], APP, TABLES)) == [1]


def test_throttle_buckets_ignore_id_spelling_and_belong_to_the_project() -> None:
    throttle = JoinCandidatesSourceThrottle()
    source_id = uuid.uuid4()

    def key(body: object, team_id: int) -> str | None:
        return throttle.get_cache_key(
            cast(Any, SimpleNamespace(data=body)), cast(APIView, SimpleNamespace(kwargs={}, team_id=team_id))
        )

    assert key({"source_id": str(source_id).upper()}, 1) == key({"source_id": source_id.hex}, 1)
    assert key({"source_id": str(source_id)}, 1) != key({"source_id": str(source_id)}, 2)
    assert key({"source_id": "not-a-uuid"}, 1) is None
    assert key([], 1) is None


def _source(team: Team, source_type: str) -> ExternalDataSource:
    return ExternalDataSource.objects.create(
        team_id=team.pk,
        source_id=str(uuid.uuid4()),
        connection_id=str(uuid.uuid4()),
        destination_id=str(uuid.uuid4()),
        source_type=source_type,
    )


def _columns(*names: str) -> dict[str, Any]:
    return {"schema_metadata": {"columns": [{"name": name, "data_type": "text"} for name in names]}}


class TestJoinCandidatesEndpoint(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.app = _source(self.team, "Postgres")
        ExternalDataSchema.objects.create(
            name="public.users",
            team_id=self.team.pk,
            source=self.app,
            sync_type_config=_columns("id", "org_id", "stripe_id", "distinct_id"),
        )
        ExternalDataSchema.objects.create(
            name="orgs",
            team_id=self.team.pk,
            source=self.app,
            sync_type_config={"schema_metadata": {"source_schema": "public", "source_table_name": "orgs"}},
        )
        self.stripe = _source(self.team, "Stripe")
        ExternalDataSchema.objects.create(
            name="customer", team_id=self.team.pk, source=self.stripe, sync_type_config=_columns("id")
        )

    def _orm(self, **changes: Any) -> dict[str, Any]:
        return {
            "table_name": "public.users",
            "column_name": "org_id",
            "target_kind": "table",
            "target_source_id": str(self.app.id),
            "target_table_name": "public.orgs",
            "target_column_name": "id",
            "origin": "orm",
            **changes,
        }

    def _post(self, candidates: list[dict[str, Any]], source_id: uuid.UUID | None = None) -> dict[str, Any]:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/data_catalog/join_candidates/",
            {"source_id": str(source_id or self.app.id), "candidates": candidates},
            format="json",
        )
        return {"status": response.status_code, "body": response.json()}

    def _stored(self) -> list[tuple[Any, ...]]:
        return list(
            JoinCandidate.objects.for_team(self.team.pk)
            .order_by("column_name")
            .values_list(
                "source_id",
                "table_name",
                "column_name",
                "target_kind",
                "target_source_id",
                "target_table_name",
                "target_column_name",
                "origin",
                "status",
            )
        )

    def test_a_valid_batch_is_stored_under_the_stored_table_names(self) -> None:
        result = self._post(
            [
                self._orm(),
                self._orm(
                    column_name="stripe_id",
                    target_source_id=str(self.stripe.id),
                    target_table_name="customer",
                    origin="vendor_id",
                ),
                {
                    "table_name": "public.users",
                    "column_name": "distinct_id",
                    "target_kind": "persons",
                    "origin": "identify",
                },
            ]
        )

        assert result == {"status": status.HTTP_200_OK, "body": {"saved": 3}}
        assert self._stored() == [
            (self.app.id, "public.users", "distinct_id", "persons", None, "", "", "identify", "pending"),
            (self.app.id, "public.users", "org_id", "table", self.app.id, "orgs", "id", "orm", "pending"),
            (
                self.app.id,
                "public.users",
                "stripe_id",
                "table",
                self.stripe.id,
                "customer",
                "id",
                "vendor_id",
                "pending",
            ),
        ]

    def test_a_refused_batch_stores_nothing_and_names_every_refused_candidate(self) -> None:
        other_org = Organization.objects.create(name="Other")
        foreign = _source(Team.objects.create(organization=other_org, name="Other"), "Stripe")

        result = self._post(
            [
                self._orm(),
                self._orm(table_name="public.invented"),
                self._orm(target_source_id=str(foreign.id)),
                {**self._orm(), "target_kind": "persons", "origin": "identify"},
            ]
        )

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert [f"candidates[{index}]" in result["body"]["detail"] for index in range(4)] == [False, True, True, True]
        assert self._stored() == []

    @parameterized.expand(
        [
            ("a dropped one is pending again", JoinCandidateStatus.DROPPED, JoinCandidateStatus.PENDING),
            ("a proposed one stays proposed", JoinCandidateStatus.PROPOSED, JoinCandidateStatus.PROPOSED),
        ]
    )
    def test_a_resent_candidate_is_stored_once(
        self, _name: str, before: JoinCandidateStatus, after: JoinCandidateStatus
    ) -> None:
        assert self._post([self._orm()])["status"] == status.HTTP_200_OK
        JoinCandidate.objects.for_team(self.team.pk).update(status=before, drop_reason="no_match")
        self.client.force_login(User.objects.create_and_join(self.organization, "second@example.com", "testtest"))

        assert self._post([self._orm(origin="vendor_id")])["status"] == status.HTTP_200_OK

        stored = JoinCandidate.objects.for_team(self.team.pk).get()
        assert (stored.status, stored.origin, stored.created_by_id) == (after, "vendor_id", self.user.id)

    @parameterized.expand([("another organization's source", False), ("a deleted source", True)])
    def test_a_source_the_team_cannot_use_is_not_found(self, _name: str, own_team: bool) -> None:
        team = self.team if own_team else Team.objects.create(organization=Organization.objects.create(), name="x")
        source = _source(team, "Postgres")
        ExternalDataSchema.objects.create(name="accounts", team_id=team.pk, source=source)
        if own_team:
            ExternalDataSource.objects.filter(id=source.id).update(deleted=True)

        result = self._post(
            [{"table_name": "accounts", "column_name": "distinct_id", "target_kind": "persons", "origin": "identify"}],
            source_id=source.id,
        )

        assert result["status"] == status.HTTP_404_NOT_FOUND
        assert self._stored() == []

    def test_a_batch_over_the_per_source_cap_stores_nothing(self) -> None:
        with patch("products.data_catalog.backend.logic.join_candidates.MAX_CANDIDATES_PER_SOURCE", 1):
            result = self._post([self._orm(), self._orm(target_table_name="public.users")])

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert self._stored() == []

    @parameterized.expand(
        [
            ("catalog scope only", ["data_catalog:write"], status.HTTP_403_FORBIDDEN),
            ("source scope only", ["external_data_source:read"], status.HTTP_403_FORBIDDEN),
            ("catalog and source scopes", ["data_catalog:write", "external_data_source:read"], status.HTTP_200_OK),
        ]
    )
    def test_a_key_needs_the_catalog_write_and_source_read_scopes(
        self, _name: str, scopes: list[str], expected: int
    ) -> None:
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(user=self.user, label="joins", secure_value=hash_key_value(key), scopes=scopes)
        self.client.force_authenticate(None)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/data_catalog/join_candidates/",
            {"source_id": str(self.app.id), "candidates": [self._orm()]},
            format="json",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected, response.content

    def test_a_member_without_source_access_is_refused(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=None,
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

        result = self._post([self._orm()])

        assert result["status"] == status.HTTP_403_FORBIDDEN, result
        assert self._stored() == []
