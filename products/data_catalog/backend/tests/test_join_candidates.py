import uuid
from collections.abc import Callable
from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade.contracts import Subject
from products.data_catalog.backend.facade.enums import JoinCandidateOrigin, JoinCandidateStatus, JoinCandidateTargetKind
from products.data_catalog.backend.logic.join_candidates import JoinCandidateSpec, refusals
from products.data_catalog.backend.models import JoinCandidate
from products.data_catalog.backend.presentation.views import CATALOG_HINTS_FLAG, JoinCandidatesSourceThrottle
from products.warehouse_sources.backend.facade.catalog_hints import SourceTable, listed_source_tables
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)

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
        pytest.param(_orm(table_name="public.events_raw", column_name="org_id "), True, id="column with a space"),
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
        flag = patch("posthoganalytics.feature_enabled", side_effect=lambda key, *a, **k: key == CATALOG_HINTS_FLAG)
        flag.start()
        self.addCleanup(flag.stop)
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

    def _post(self, candidates: list[dict[str, Any]], source_id: uuid.UUID | int | None = None) -> dict[str, Any]:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/data_catalog/join_candidates/",
            {"source_id": source_id or self.app.id, "candidates": candidates},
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
        first_change = JoinCandidate.objects.for_team(self.team.pk).get().updated_at
        self.client.force_login(User.objects.create_and_join(self.organization, "second@example.com", "testtest"))

        assert self._post([self._orm(origin="vendor_id")]) == {"status": status.HTTP_200_OK, "body": {"saved": 0}}

        stored = JoinCandidate.objects.for_team(self.team.pk).get()
        assert (stored.status, stored.origin, stored.created_by_id) == (after, "vendor_id", self.user.id)
        assert first_change is not None and stored.updated_at is not None
        assert stored.updated_at > first_change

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

    def test_a_source_at_the_cap_takes_its_stored_joins_again_but_no_new_one(self) -> None:
        assert self._post([self._orm()])["status"] == status.HTTP_200_OK

        with patch("products.data_catalog.backend.logic.join_candidates.MAX_CANDIDATES_PER_SOURCE", 1):
            resent = self._post([self._orm()])
            new = self._post([self._orm(target_table_name="public.users")])

        assert (resent["status"], new["status"]) == (status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST)
        assert len(self._stored()) == 1

    def test_a_source_of_a_child_environment_takes_candidates_on_the_project_route(self) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Child environment"
        )
        source = _source(environment, "Postgres")
        ExternalDataSchema.objects.create(name="accounts", team_id=environment.pk, source=source)

        result = self._post(
            [{"table_name": "accounts", "column_name": "distinct_id", "target_kind": "persons", "origin": "identify"}],
            source_id=source.id,
        )

        assert result == {"status": status.HTTP_200_OK, "body": {"saved": 1}}
        assert JoinCandidate.objects.for_team(environment.pk).filter(source_id=source.id).count() == 1

    @parameterized.expand([("parent environment only", False, 404), ("both environments", True, 200)])
    def test_a_key_reaches_a_child_environment_source_only_with_that_environment(
        self, _name: str, both: bool, expected: int
    ) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Child environment"
        )
        source = _source(environment, "Postgres")
        ExternalDataSchema.objects.create(name="accounts", team_id=environment.pk, source=source)
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="joins",
            secure_value=hash_key_value(key),
            scopes=["data_catalog:write", "external_data_source:read"],
            scoped_teams=[self.team.pk, environment.pk] if both else [self.team.pk],
        )
        self.client.force_authenticate(None)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/data_catalog/join_candidates/",
            {
                "source_id": str(source.id),
                "candidates": [
                    {
                        "table_name": "accounts",
                        "column_name": "distinct_id",
                        "target_kind": "persons",
                        "origin": "identify",
                    }
                ],
            },
            format="json",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected, response.content

    @parameterized.expand(
        [
            ("catalog scope only", ["data_catalog:write"], status.HTTP_403_FORBIDDEN),
            ("source scope only", ["external_data_source:read"], status.HTTP_403_FORBIDDEN),
            ("no query scope", ["data_catalog:write", "external_data_source:read"], status.HTTP_403_FORBIDDEN),
            (
                "every scope",
                ["data_catalog:write", "external_data_source:read", "query:read"],
                status.HTTP_200_OK,
            ),
        ]
    )
    def test_a_key_needs_the_catalog_source_and_query_scopes(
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

    def test_a_member_without_query_access_cannot_send(self) -> None:
        self._limit_member("query", None)
        assert self._post([self._orm()])["status"] == status.HTTP_403_FORBIDDEN

    def test_the_endpoint_is_off_without_the_flag(self) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=False):
            result = self._post([self._orm()])

        assert result["status"] == status.HTTP_404_NOT_FOUND
        assert not JoinCandidate.objects.for_team(self.team.id).exists()

    def _limit_member(self, resource: str, resource_id: str | None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

    def _vendor(self) -> dict[str, Any]:
        return self._orm(
            column_name="stripe_id",
            target_source_id=str(self.stripe.id),
            target_table_name="customer",
            origin="vendor_id",
        )

    @parameterized.expand(
        [
            ("every source", lambda self: None, status.HTTP_404_NOT_FOUND),
            ("the starting source", lambda self: str(self.app.id), status.HTTP_404_NOT_FOUND),
            ("the target source", lambda self: str(self.stripe.id), status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_source_the_member_may_not_view_answers_like_a_missing_one(
        self, _name: str, resource_id: Callable[["TestJoinCandidatesEndpoint"], str | None], expected: int
    ) -> None:
        self._limit_member("external_data_source", resource_id(self))

        result = self._post([self._vendor()])

        assert result["status"] == expected, result
        assert "customer" not in str(result["body"])
        assert self._stored() == []

    def test_a_synced_table_the_member_may_not_view_is_refused(self) -> None:
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="Parquet",
            team=self.team,
            credential=DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team),
            url_pattern="https://bucket.s3/data/*",
            external_data_source=self.stripe,
        )
        ExternalDataSchema.objects.filter(source=self.stripe, name="customer").update(table=table)
        assert self._post([self._vendor()])["status"] == status.HTTP_200_OK
        JoinCandidate.objects.for_team(self.team.pk).delete()
        self._limit_member("warehouse_table", str(table.id))

        assert self._post([self._vendor()])["status"] == status.HTTP_400_BAD_REQUEST
        assert self._stored() == []

    def test_a_malformed_batch_names_every_bad_candidate(self) -> None:
        result = self._post([self._orm(), self._orm(target_source_id="nope"), self._orm(origin="guess")])

        assert result["status"] == status.HTTP_400_BAD_REQUEST
        assert "candidates[1]: target_source_id: " in result["body"]["detail"]
        assert "candidates[2]: origin: " in result["body"]["detail"]

    def test_a_call_without_access_does_not_use_up_the_source_limit(self) -> None:
        with patch.object(JoinCandidatesSourceThrottle, "rate", "1/hour"):
            self._limit_member("external_data_source", str(self.app.id))
            refused = self._post([self._orm()])["status"]
            self.client.force_login(User.objects.create_and_join(self.organization, "second@example.com", "testtest"))
            # The same source with its id spelled in another way, so the second call is over the limit.
            statuses = [self._post([self._orm()], source_id=id_)["status"] for id_ in (self.app.id, self.app.id.int)]

        assert [refused, *statuses] == [
            status.HTTP_404_NOT_FOUND,
            status.HTTP_200_OK,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_every_environment_route_to_a_source_shares_one_limit(self) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Child environment"
        )
        source = _source(environment, "Postgres")
        ExternalDataSchema.objects.create(name="accounts", team_id=environment.pk, source=source)
        body = {
            "source_id": str(source.id),
            "candidates": [
                {"table_name": "accounts", "column_name": "distinct_id", "target_kind": "persons", "origin": "identify"}
            ],
        }

        with patch.object(JoinCandidatesSourceThrottle, "rate", "1/hour"):
            statuses = [
                self.client.post(
                    f"/api/projects/{team_id}/data_catalog/join_candidates/", body, format="json"
                ).status_code
                for team_id in (self.team.pk, environment.pk)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    def test_each_source_looks_up_only_its_own_names(self) -> None:
        other = _source(self.team, "Postgres")
        for name in ("orders", "invoices"):
            ExternalDataSchema.objects.create(name=name, team_id=self.team.pk, source=other)
        names = {self.app.id: {"invoices"}, other.id: {"orders"}}

        listed = listed_source_tables(self.team.pk, names, subject=Subject(user_id=self.user.id))

        # A name sent for one source does not load the table of that name in another source.
        assert set(listed[other.id]) == {"orders"}

    def test_a_name_that_matches_too_many_schemas_is_refused(self) -> None:
        for _ in range(3):
            ExternalDataSchema.objects.create(name="orgs", team_id=self.team.pk, source=self.app)

        with patch("products.warehouse_sources.backend.logic.catalog_hints.MAX_LISTED_SCHEMAS", 3):
            response = self._post([self._orm()])

        assert response["status"] == status.HTTP_400_BAD_REQUEST
        assert self._stored() == []

    def test_the_access_check_loads_no_connection_settings(self) -> None:
        with CaptureQueriesContext(connection) as captured:
            listed_source_tables(self.team.pk, {self.app.id: {"users"}}, subject=Subject(user_id=self.user.id))

        source_reads = [query["sql"] for query in captured if 'FROM "posthog_externaldatasource"' in query["sql"]]
        assert source_reads and not any("job_inputs" in sql for sql in source_reads)

    def test_the_lookup_cost_does_not_grow_with_the_number_of_target_sources(self) -> None:
        targets = {}
        for _ in range(3):
            source = _source(self.team, "Stripe")
            ExternalDataSchema.objects.create(name="customer", team_id=self.team.pk, source=source)
            targets[source.id] = {"customer"}
        subject = Subject(user_id=self.user.id)

        def queries(names: dict[uuid.UUID, set[str]]) -> int:
            with CaptureQueriesContext(connection) as captured:
                assert listed_source_tables(self.team.pk, names, subject=subject).keys() == names.keys()
            return len(captured)

        queries(targets)
        assert queries(targets) == queries(dict(list(targets.items())[:1]))
