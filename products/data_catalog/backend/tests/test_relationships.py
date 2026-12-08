from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest, BaseTest, NonAtomicBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError, close_old_connections, transaction

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.hogql.database.lazy_join_tags import DATA_WAREHOUSE_EXPERIMENTS
from posthog.hogql.errors import QueryError

from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.rate_limit import HogQLQueryThrottle

from products.data_catalog.backend.facade.enums import JoinCandidateOrigin, JoinCandidateTargetKind, RelationshipStatus
from products.data_catalog.backend.logic import metrics, relationships
from products.data_catalog.backend.logic.exceptions import CatalogConflict
from products.data_catalog.backend.logic.relationships import accept_proposal, propose_relationship, reject_proposal
from products.data_catalog.backend.models import JoinCandidate, RelationshipProposal
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseJoin

# events and persons always exist in the HogQL database, so propose-time existence checks pass.
_JOIN: dict[str, Any] = {
    "source_table_name": "events",
    "source_table_key": "distinct_id",
    "joining_table_name": "persons",
    "joining_table_key": "id",
    "field_name": "linked_person",
}


class TestRelationshipModel(BaseTest):
    def test_undirected_fingerprint_is_unique(self) -> None:
        RelationshipProposal.objects.for_team(self.team.id).create(
            team=self.team, undirected_fingerprint="abc", **_JOIN
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            RelationshipProposal.objects.for_team(self.team.id).create(
                team=self.team, undirected_fingerprint="abc", **_JOIN
            )


class TestProposeRelationship(BaseTest):
    def test_unknown_table_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            propose_relationship(team=self.team, user=self.user, **{**_JOIN, "source_table_name": "made_up_table"})

    def test_reverse_orientation_is_deduped(self) -> None:
        propose_relationship(team=self.team, user=self.user, **_JOIN)
        with self.assertRaises(CatalogConflict):
            propose_relationship(
                team=self.team,
                user=self.user,
                source_table_name="persons",
                source_table_key="id",
                joining_table_name="events",
                joining_table_key="distinct_id",
                field_name="linked_events",
            )

    def test_equivalent_key_formatting_is_deduped(self) -> None:
        propose_relationship(team=self.team, user=self.user, **_JOIN)
        with self.assertRaises(CatalogConflict):
            propose_relationship(
                team=self.team,
                user=self.user,
                **{**_JOIN, "source_table_key": " distinct_id ", "joining_table_key": " id "},
            )


class TestAcceptProposal(BaseTest):
    def _propose(self) -> RelationshipProposal:
        return propose_relationship(team=self.team, user=self.user, **_JOIN)

    def test_accept_creates_one_join_and_is_idempotent(self) -> None:
        proposal = self._propose()
        with patch.object(relationships, "execute_hogql_query"):  # mock the ClickHouse probe boundary
            accepted = accept_proposal(proposal, self.user)
            accept_proposal(proposal, self.user)  # idempotent

        assert accepted.status == RelationshipStatus.ACCEPTED
        assert accepted.created_join_id is not None
        assert DataWarehouseJoin.objects.filter(team_id=self.team.id, source_table_name="events").count() == 1

    def test_broken_join_probe_rejects(self) -> None:
        proposal = self._propose()
        with patch.object(relationships, "execute_hogql_query", side_effect=QueryError("no such column")):
            with self.assertRaises(ValidationError):
                accept_proposal(proposal, self.user)
        proposal.refresh_from_db()
        assert proposal.status == RelationshipStatus.PROPOSED  # not promoted

    def test_field_name_collision_rejected(self) -> None:
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="x",
            joining_table_name="other",
            joining_table_key="y",
            field_name="linked_person",
        )
        proposal = self._propose()
        with patch.object(relationships, "execute_hogql_query"):
            with self.assertRaises(ValidationError):
                accept_proposal(proposal, self.user)

    def test_physical_field_name_collision_rejected(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **{**_JOIN, "field_name": "timestamp"})
        with patch.object(relationships, "execute_hogql_query"):
            with self.assertRaises(ValidationError):
                accept_proposal(proposal, self.user)

    def test_builtin_lazy_field_name_collision_rejected(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **{**_JOIN, "field_name": "group_0"})
        with patch.object(relationships, "execute_hogql_query"):
            with self.assertRaises(ValidationError):
                accept_proposal(proposal, self.user)

    def test_experiments_optimized_probe_uses_experiments_resolver(self) -> None:
        # An experiments-optimized events join resolves through DATA_WAREHOUSE_EXPERIMENTS at query
        # time; the probe must build it the same way so an invalid experiments_timestamp_key is caught
        # during review instead of the plain equality resolver silently passing it.
        proposal = propose_relationship(
            team=self.team,
            user=self.user,
            source_table_name="persons",
            source_table_key="id",
            joining_table_name="events",
            joining_table_key="person_id",
            field_name="linked_events",
            configuration={"experiments_optimized": True, "experiments_timestamp_key": "timestamp"},
        )
        captured: dict[str, str] = {}

        def _capture(**kwargs: Any) -> None:
            database = kwargs["context"].database
            captured["resolver"] = database.get_table("persons").fields["_catalog_probe"].resolver

        with patch.object(relationships, "execute_hogql_query", side_effect=_capture):
            accept_proposal(proposal, self.user)

        assert captured["resolver"] == DATA_WAREHOUSE_EXPERIMENTS

    @parameterized.expand([("empty_dict", {}), ("null", None)])
    def test_exact_existing_join_is_reused(self, _name: str, configuration: dict[str, Any] | None) -> None:
        join = DataWarehouseJoin.objects.create(team=self.team, configuration=configuration, **_JOIN)
        proposal = self._propose()
        with patch.object(relationships, "execute_hogql_query"):
            accepted = accept_proposal(proposal, self.user)

        assert accepted.created_join_id == join.id
        assert DataWarehouseJoin.objects.filter(team_id=self.team.id, field_name=_JOIN["field_name"]).count() == 1


class TestRejectProposal(BaseTest):
    def test_reject_persists_reason(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        rejected = reject_proposal(proposal, self.user, "wrong keys")
        assert rejected.status == RelationshipStatus.REJECTED
        assert rejected.rejection_reason == "wrong keys"

    def test_accepted_proposal_cannot_be_rejected(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        with patch.object(relationships, "execute_hogql_query"):
            accepted = accept_proposal(proposal, self.user)

        with self.assertRaises(ValidationError):
            reject_proposal(accepted, self.user, "changed my mind")

        accepted.refresh_from_db()
        assert accepted.status == RelationshipStatus.ACCEPTED
        assert accepted.created_join_id is not None
        assert DataWarehouseJoin.objects.filter(pk=accepted.created_join_id, deleted=False).exists()


class TestRelationshipConcurrency(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def _run_concurrently(self, operations: list[str], proposal_ids: list[str]) -> list[str]:
        barrier = Barrier(len(operations))

        def run(operation: str, proposal_id: str) -> str:
            close_old_connections()
            try:
                proposal = RelationshipProposal.objects.for_team(self.team.id).get(pk=proposal_id)
                barrier.wait()
                if operation == "accept":
                    accept_proposal(proposal, None)
                else:
                    reject_proposal(proposal, None, "not valid")
                return operation
            except ValidationError:
                return "validation_error"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            futures = [
                executor.submit(run, operation, proposal_id)
                for operation, proposal_id in zip(operations, proposal_ids, strict=True)
            ]
            return [future.result() for future in futures]

    def test_concurrent_accept_and_reject_leave_consistent_state(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        with patch.object(relationships, "execute_hogql_query"):
            results = self._run_concurrently(["accept", "reject"], [str(proposal.id), str(proposal.id)])

        proposal.refresh_from_db()
        assert results.count("validation_error") == 1
        assert proposal.status in {RelationshipStatus.ACCEPTED, RelationshipStatus.REJECTED}
        assert DataWarehouseJoin.objects.filter(team_id=self.team.id, field_name=_JOIN["field_name"]).count() == (
            1 if proposal.status == RelationshipStatus.ACCEPTED else 0
        )

    def test_concurrent_accepts_with_same_accessor_create_one_join(self) -> None:
        first = propose_relationship(team=self.team, user=self.user, **_JOIN)
        second = propose_relationship(
            team=self.team,
            user=self.user,
            **{**_JOIN, "source_table_key": "uuid", "joining_table_key": "created_at"},
        )
        with patch.object(relationships, "execute_hogql_query"):
            results = self._run_concurrently(["accept", "accept"], [str(first.id), str(second.id)])

        assert results.count("accept") == 1
        assert results.count("validation_error") == 1
        assert DataWarehouseJoin.objects.filter(team_id=self.team.id, field_name=_JOIN["field_name"]).count() == 1


class TestRelationshipAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/data_catalog/relationship_proposals/"

    @parameterized.expand(
        [
            (field, status_filter)
            for field in ("source_table_name", "joining_table_name", "reasoning")
            for status_filter in ("proposed", "rejected")
        ]
    )
    def test_search_combines_with_status(self, field: str, status_filter: str) -> None:
        matches: dict[str, RelationshipProposal] = {}
        for proposal_status in (RelationshipStatus.PROPOSED, RelationshipStatus.REJECTED):
            matches[proposal_status] = RelationshipProposal.objects.for_team(self.team.id).create(
                team=self.team,
                undirected_fingerprint=f"matching-{proposal_status}",
                status=proposal_status,
                **{**_JOIN, field: "activation"},
            )
        RelationshipProposal.objects.for_team(self.team.id).create(
            team=self.team, undirected_fingerprint="unrelated", **_JOIN
        )

        response = self.client.get(self.url, {"search": "activation", "status": status_filter})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()["results"]] == [str(matches[status_filter].id)]

    def test_create_proposal(self) -> None:
        response = self.client.post(self.url, _JOIN, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["status"] == RelationshipStatus.PROPOSED
        proposal_id = response.json()["id"]
        for table_name in (_JOIN["source_table_name"], _JOIN["joining_table_name"]):
            listed = self.client.get(self.url, {"table_name": table_name})
            assert [item["id"] for item in listed.json()["results"]] == [proposal_id]
        assert self.client.get(self.url, {"table_name": "unrelated"}).json()["results"] == []

    def test_duplicate_pair_returns_409_with_proposal_id(self) -> None:
        # The dedupe conflict must render through the HTTP exception handler and hand back the
        # existing proposal's id — it's what lets an agent link to the proposal instead of retrying.
        first = self.client.post(self.url, _JOIN, format="json")
        assert first.status_code == status.HTTP_201_CREATED, first.json()
        reversed_join = {
            **_JOIN,
            "source_table_name": _JOIN["joining_table_name"],
            "source_table_key": _JOIN["joining_table_key"],
            "joining_table_name": _JOIN["source_table_name"],
            "joining_table_key": _JOIN["source_table_key"],
        }
        response = self.client.post(self.url, reversed_join, format="json")
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        body = response.json()
        assert body["code"] == "catalog_conflict"
        assert "already exists" in body["detail"]
        assert body["extra"]["proposal_id"] == first.json()["id"]

    def test_create_proposal_rejects_malformed_join_key(self) -> None:
        response = self.client.post(self.url, {**_JOIN, "source_table_key": "("}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            (
                "without_approval_scope",
                ["data_catalog:read", "data_catalog:write", "query:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "without_query_scope",
                ["data_catalog:read", "data_catalog:write", "data_catalog_approval:write", "warehouse_view:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "without_warehouse_view_scope",
                ["data_catalog:read", "data_catalog:write", "data_catalog_approval:write", "query:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "with_all_scopes",
                [
                    "data_catalog:read",
                    "data_catalog:write",
                    "data_catalog_approval:write",
                    "query:read",
                    "warehouse_view:write",
                ],
                status.HTTP_200_OK,
            ),
        ]
    )
    def test_accept_requires_approval_query_and_warehouse_view_scopes(
        self, _name: str, scopes: list[str], expected_status: int
    ) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=scopes,
        )
        self.client.logout()
        with patch.object(relationships, "execute_hogql_query"):
            response = self.client.post(f"{self.url}{proposal.id}/accept/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == expected_status

    def test_accept_uses_hogql_query_throttle(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        with (
            patch.object(HogQLQueryThrottle, "allow_request", return_value=False),
            patch.object(HogQLQueryThrottle, "wait", return_value=None),
        ):
            response = self.client.post(f"{self.url}{proposal.id}/accept/")
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    def test_a_member_without_table_access_cannot_reach_a_proposal_with_match_counts(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        JoinCandidate.objects.for_team(self.team.id).create(
            team=self.team,
            source_id=uuid4(),
            table_name="users",
            column_name="id",
            target_kind=JoinCandidateTargetKind.PERSONS,
            origin=JoinCandidateOrigin.IDENTIFY,
            fingerprint="users.id",
            proposal=proposal,
        )
        # The fixture joins two built-in tables, so the warehouse names leave them out. The test names them here.
        known = patch.object(relationships, "_known_table_names", return_value={"events"})
        self.enterContext(known)
        assert len(self.client.get(self.url).json()["results"]) == 1

        # The list still has the old answer in its cache. A review decision checks the access again.
        with patch.object(relationships, "denied_tables_for_user", return_value={"persons"}):
            accepted = self.client.post(f"{self.url}{proposal.id}/accept/")
            rejected = self.client.post(f"{self.url}{proposal.id}/reject/")
        cache.clear()
        with patch.object(metrics, "denied_tables_for_user", return_value={"persons"}):
            listed = self.client.get(self.url).json()["results"]

        assert listed == []
        assert accepted.status_code == rejected.status_code == status.HTTP_404_NOT_FOUND
        proposal.refresh_from_db()
        assert proposal.status == RelationshipStatus.PROPOSED

    def test_a_sent_candidate_that_links_to_a_join_from_persons_keeps_it_visible(self) -> None:
        reverse = {
            "source_table_name": "persons",
            "source_table_key": "id",
            "joining_table_name": "events",
            "joining_table_key": "distinct_id",
            "field_name": "events_of_person",
        }
        proposal = propose_relationship(team=self.team, user=self.user, **reverse)
        JoinCandidate.objects.for_team(self.team.id).create(
            team=self.team,
            source_id=uuid4(),
            table_name="events",
            column_name="distinct_id",
            target_kind=JoinCandidateTargetKind.PERSONS,
            origin=JoinCandidateOrigin.IDENTIFY,
            fingerprint="events.distinct_id",
            proposal=proposal,
        )
        self.enterContext(patch.object(relationships, "_known_table_names", return_value={"events"}))

        assert [row["id"] for row in self.client.get(self.url).json()["results"]] == [str(proposal.id)]
        with patch.object(relationships, "execute_hogql_query"):
            assert self.client.post(f"{self.url}{proposal.id}/reject/").status_code == status.HTTP_200_OK

    def test_a_proposal_that_a_person_wrote_is_hidden_from_a_reader_without_table_access(self) -> None:
        propose_relationship(team=self.team, user=self.user, **_JOIN)

        with patch.object(metrics, "denied_tables_for_user", return_value={"events"}):
            assert self.client.get(self.url).json()["results"] == []

    def test_a_proposal_on_a_deleted_view_is_hidden(self) -> None:
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="paying_users", query={"kind": "HogQLQuery", "query": "SELECT distinct_id FROM events"}
        )
        propose_relationship(
            team=self.team,
            user=self.user,
            source_table_name="paying_users",
            source_table_key="distinct_id",
            joining_table_name="persons",
            joining_table_key="id",
            field_name="person",
        )
        assert len(self.client.get(self.url).json()["results"]) == 1

        view.soft_delete()
        cache.clear()

        assert self.client.get(self.url).json()["results"] == []

    def test_reject_via_api(self) -> None:
        proposal = propose_relationship(team=self.team, user=self.user, **_JOIN)
        response = self.client.post(f"{self.url}{proposal.id}/reject/", {"rejection_reason": "nope"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status"] == RelationshipStatus.REJECTED
