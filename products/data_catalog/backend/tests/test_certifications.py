from typing import Any

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, transaction
from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database

from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.test.warehouse_access import deny_warehouse_object_to_member

from products.data_catalog.backend.facade.enums import CertificationStatus
from products.data_catalog.backend.logic.certifications import (
    certifications_for_team,
    certify,
    deprecate,
    propose_certification,
    revoke_certification,
)
from products.data_catalog.backend.logic.exceptions import CatalogConflict
from products.data_catalog.backend.models import TableCertification
from products.data_catalog.backend.presentation.serializers import (
    CertificationCreateSerializer,
    CertificationSerializer,
)
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSource,
)


def _table(
    team: Team,
    name: str = "stripe_customers",
    external_data_source: ExternalDataSource | None = None,
) -> DataWarehouseTable:
    return DataWarehouseTable.objects.create(
        name=name,
        format="Parquet",
        team=team,
        url_pattern="s3://bucket/x",
        external_data_source=external_data_source,
    )


def _external_source(team: Team, source_id: str = "stripe", prefix: str | None = None) -> ExternalDataSource:
    return ExternalDataSource.objects.create(
        team=team,
        source_id=source_id,
        connection_id=source_id,
        status=ExternalDataSource.Status.COMPLETED,
        source_type="Stripe",
        prefix=prefix,
    )


def _view(team: Team, name: str = "revenue_view") -> DataWarehouseSavedQuery:
    return DataWarehouseSavedQuery.objects.create(team=team, name=name, query={"kind": "HogQLQuery"})


_CHECK_ACCESS = (
    "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_object"
)


def _deny_warehouse_targets(obj: Any = None, *args: Any, **kwargs: Any) -> bool:
    return type(obj).__name__ not in ("DataWarehouseTable", "DataWarehouseSavedQuery")


class TestTableCertificationModel(BaseTest):
    def test_requires_exactly_one_target(self) -> None:
        table = _table(self.team)
        view = DataWarehouseSavedQuery.objects.create(team=self.team, name="v", query={"kind": "HogQLQuery"})
        with self.assertRaises(IntegrityError), transaction.atomic():
            TableCertification.objects.for_team(self.team.id).create(team=self.team, table=table, saved_query=view)

    def test_requires_at_least_one_target(self) -> None:
        with self.assertRaises(IntegrityError), transaction.atomic():
            TableCertification.objects.for_team(self.team.id).create(team=self.team)

    @parameterized.expand([("table",), ("view",)])
    def test_one_certification_per_target(self, target_type: str) -> None:
        target = _table(self.team) if target_type == "table" else _view(self.team)
        target_fields = {"table": target} if target_type == "table" else {"saved_query": target}
        TableCertification.objects.for_team(self.team.id).create(team=self.team, **target_fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TableCertification.objects.for_team(self.team.id).create(team=self.team, **target_fields)


class TestCertificationLogic(BaseTest):
    @parameterized.expand(
        [("table_id", "table"), ("table_name", "table"), ("saved_query_id", "view"), ("view_name", "view")]
    )
    def test_propose_by_selector(self, selector: str, target_type: str) -> None:
        target = _table(self.team) if target_type == "table" else _view(self.team)
        selector_kwargs: dict[str, Any] = {selector: str(target.id) if selector.endswith("_id") else target.name}

        certification = propose_certification(team=self.team, user=self.user, **selector_kwargs)

        assert certification.status == CertificationStatus.PROPOSED
        assert certification.proposed_status == CertificationStatus.CERTIFIED
        assert certification.created_by_id == self.user.id
        assert certification.table_id == (target.id if target_type == "table" else None)
        assert certification.saved_query_id == (target.id if target_type == "view" else None)

    @parameterized.expand(
        [
            ("dotted", "stripe_subscriptions", None, "stripe.subscriptions", True),
            ("prefixed", "stripe_subscriptions", "prod_", "stripe.prod.subscriptions", True),
            ("raw", "stripe_subscriptions", None, "stripe_subscriptions", True),
            ("mixed_case_stored_name", "Stripe_Subscriptions", None, "stripe.subscriptions", True),
            ("missing_dotted", "stripe_subscriptions", None, "stripe.refunds", False),
        ]
    )
    def test_propose_by_external_table_name(
        self, _name: str, table_name: str, source_prefix: str | None, selector: str, found: bool
    ) -> None:
        table = _table(
            self.team, name=table_name, external_data_source=_external_source(self.team, prefix=source_prefix)
        )

        if not found:
            with self.assertRaises(ValidationError) as error:
                propose_certification(team=self.team, user=self.user, table_name=selector)
            assert "table_name" in error.exception.detail
            return

        certification = propose_certification(team=self.team, user=self.user, table_name=selector)

        assert certification.table_id == table.id

    def test_propose_deprecation_records_intent_and_settles(self) -> None:
        table = _table(self.team)
        cert = propose_certification(
            team=self.team, user=self.user, table_id=str(table.id), proposed_status=CertificationStatus.DEPRECATED
        )
        assert cert.status == CertificationStatus.PROPOSED
        assert cert.proposed_status == CertificationStatus.DEPRECATED

        assert deprecate(cert, self.user).status == CertificationStatus.DEPRECATED

    def test_propose_rejects_invalid_proposed_status(self) -> None:
        table = _table(self.team)
        with self.assertRaisesMessage(ValidationError, "certified"):
            propose_certification(team=self.team, user=self.user, table_id=str(table.id), proposed_status="proposed")

    def test_ambiguous_table_name_returns_candidates(self) -> None:
        first_source = _external_source(self.team, source_id="stripe-first")
        second_source = _external_source(self.team, source_id="stripe-second")
        first_table = _table(self.team, name="stripe_subscriptions", external_data_source=first_source)
        second_table = _table(self.team, name="stripe_subscriptions", external_data_source=second_source)

        with self.assertRaises(CatalogConflict) as error:
            propose_certification(team=self.team, user=self.user, table_name="stripe.subscriptions")

        candidates = error.exception.extra["candidates"]
        assert {candidate["id"] for candidate in candidates} == {str(first_table.id), str(second_table.id)}
        assert {candidate["name"] for candidate in candidates} == {"stripe_subscriptions"}
        assert {candidate["source_id"] for candidate in candidates} == {str(first_source.id), str(second_source.id)}
        assert {candidate["source_prefix"] for candidate in candidates} == {None}

    @parameterized.expand(
        [("table_id", "table"), ("table_name", "table"), ("saved_query_id", "view"), ("view_name", "view")]
    )
    def test_denied_target_reads_as_missing(self, selector: str, target_type: str) -> None:
        target = _table(self.team) if target_type == "table" else _view(self.team)
        selector_kwargs: dict[str, Any] = {selector: str(target.id) if selector.endswith("_id") else target.name}

        with patch(_CHECK_ACCESS, side_effect=_deny_warehouse_targets):
            with self.assertRaises(ValidationError):
                propose_certification(team=self.team, user=self.user, **selector_kwargs)

        assert not TableCertification.objects.for_team(self.team.id).exists()

    def test_mixed_visibility_dotted_name_resolves_to_visible_candidate(self) -> None:
        visible = _table(
            self.team, name="stripe_subscriptions", external_data_source=_external_source(self.team, source_id="a")
        )
        hidden = _table(
            self.team, name="stripe_subscriptions", external_data_source=_external_source(self.team, source_id="b")
        )

        with patch(_CHECK_ACCESS, side_effect=lambda obj=None, *a, **k: getattr(obj, "id", None) != hidden.id):
            certification = propose_certification(team=self.team, user=self.user, table_name="stripe.subscriptions")

        assert certification.table_id == visible.id

    def test_all_denied_dotted_candidates_read_as_missing(self) -> None:
        for source_id in ("a", "b"):
            _table(
                self.team,
                name="stripe_subscriptions",
                external_data_source=_external_source(self.team, source_id=source_id),
            )

        with patch(_CHECK_ACCESS, side_effect=_deny_warehouse_targets):
            with self.assertRaises(ValidationError) as error:
                propose_certification(team=self.team, user=self.user, table_name="stripe.subscriptions")

        assert "table_name" in error.exception.detail

    def test_system_caller_bypasses_object_access(self) -> None:
        table = _table(self.team)

        with patch(_CHECK_ACCESS, side_effect=AssertionError("system callers must skip the access check")):
            certification = propose_certification(team=self.team, user=None, table_id=str(table.id))

        assert certification.table_id == table.id

    @parameterized.expand([("table_id", "table"), ("saved_query_id", "view")])
    def test_duplicate_target_conflicts(self, selector: str, target_type: str) -> None:
        target = _table(self.team) if target_type == "table" else _view(self.team)
        target_selector: dict[str, Any] = {selector: str(target.id)}
        propose_certification(team=self.team, user=self.user, **target_selector)
        with self.assertRaises(CatalogConflict):
            propose_certification(team=self.team, user=self.user, **target_selector)

    @parameterized.expand(
        [
            ("table_id", "saved_query_id"),
            ("table_id", "table_name"),
            ("table_id", "view_name"),
            ("saved_query_id", "table_name"),
            ("saved_query_id", "view_name"),
            ("table_name", "view_name"),
        ]
    )
    def test_rejects_mixed_selectors(self, first_selector: str, second_selector: str) -> None:
        table = _table(self.team)
        view = _view(self.team)
        selector_values = {
            "table_id": str(table.id),
            "saved_query_id": str(view.id),
            "table_name": table.name,
            "view_name": view.name,
        }

        mixed_selectors: dict[str, Any] = {
            first_selector: selector_values[first_selector],
            second_selector: selector_values[second_selector],
        }
        with self.assertRaisesMessage(ValidationError, "exactly one"):
            propose_certification(team=self.team, user=self.user, **mixed_selectors)

    def test_concurrent_duplicate_conflicts(self) -> None:
        table = _table(self.team)
        winning_certification = TableCertification(team=self.team, table=table)
        certification_queryset = MagicMock()
        certification_queryset.filter.return_value.first.side_effect = [None, winning_certification]
        certification_queryset.create.side_effect = IntegrityError

        with (
            patch.object(TableCertification.objects, "for_team", return_value=certification_queryset),
            self.assertRaises(CatalogConflict),
        ):
            propose_certification(team=self.team, user=self.user, table_id=str(table.id))

    def test_certify_and_deprecate_set_status_and_are_idempotent(self) -> None:
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id))

        certified = certify(cert, self.user)
        assert certified.status == CertificationStatus.CERTIFIED
        assert certified.certified_by_id == self.user.id
        assert certify(cert, self.user).status == CertificationStatus.CERTIFIED

        assert deprecate(cert, self.user).status == CertificationStatus.DEPRECATED

    def test_revoke_hard_deletes(self) -> None:
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id))
        revoke_certification(cert, self.user)
        assert not TableCertification.objects.for_team(self.team.id).filter(pk=cert.pk).exists()

    @parameterized.expand([("table",), ("view",), ("external_source",)])
    def test_soft_deleted_target_excluded(self, target_type: str) -> None:
        source = None
        if target_type == "external_source":
            source = ExternalDataSource.objects.create(
                team=self.team,
                source_id="stripe",
                connection_id="stripe",
                status=ExternalDataSource.Status.COMPLETED,
                source_type="Stripe",
            )
        target = _view(self.team) if target_type == "view" else _table(self.team, external_data_source=source)
        selector_kwargs: dict[str, Any] = {("saved_query_id" if target_type == "view" else "table_id"): str(target.id)}
        propose_certification(team=self.team, user=self.user, **selector_kwargs)
        assert certifications_for_team(self.team).count() == 1

        deleted_object = source or target
        deleted_object.deleted = True
        deleted_object.save()

        assert certifications_for_team(self.team).count() == 0

    def test_serializes_mixed_certifications_in_one_query(self) -> None:
        table = _table(self.team, name="stripe_subscriptions", external_data_source=_external_source(self.team))
        table_certification = propose_certification(team=self.team, user=self.user, table_id=str(table.id))
        certify(table_certification, self.user)
        propose_certification(team=self.team, user=self.user, saved_query_id=str(_view(self.team).id))

        with self.assertNumQueries(1):
            serialized = CertificationSerializer(certifications_for_team(self.team), many=True).data

        assert {certification["target_type"] for certification in serialized} == {"table", "view"}
        assert {certification["target_name"] for certification in serialized} == {
            "stripe.subscriptions",
            "revenue_view",
        }
        assert any(certification["certified_by"] is None for certification in serialized)

    def test_proposal_stays_in_the_requested_environment(self) -> None:
        child_team = Team.objects.create(
            organization=self.organization,
            project=self.project,
            parent_team=self.team,
            name="Child environment",
        )
        table = _table(child_team)

        certification = propose_certification(team=child_team, user=self.user, table_id=str(table.id))

        assert certification.team_id == child_team.id
        assert certifications_for_team(child_team).get() == certification
        assert not certifications_for_team(self.team).exists()

    def test_certifications_are_isolated_between_project_environments(self) -> None:
        child_team = Team.objects.create(
            organization=self.organization,
            project=self.project,
            parent_team=self.team,
            name="Child environment",
        )
        parent_certification = propose_certification(
            team=self.team,
            user=self.user,
            table_id=str(_table(self.team, name="parent_table").id),
        )
        child_certification = propose_certification(
            team=child_team,
            user=self.user,
            table_id=str(_table(child_team, name="child_table").id),
        )

        assert list(certifications_for_team(self.team)) == [parent_certification]
        assert list(certifications_for_team(child_team)) == [child_certification]


class TestCertificationAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/data_catalog/certifications/"

    def test_list_filters_status_before_pagination(self) -> None:
        certified = TableCertification.objects.for_team(self.team.id).create(
            team=self.team, table=_table(self.team, "approved_source"), status=CertificationStatus.CERTIFIED
        )
        TableCertification.objects.for_team(self.team.id).create(
            team=self.team, table=_table(self.team, "proposed_source"), status=CertificationStatus.PROPOSED
        )

        response = self.client.get(self.url, {"status": "certified", "limit": "1"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["count"] == 1
        assert [row["id"] for row in response.json()["results"]] == [str(certified.id)]

    @parameterized.expand(
        [
            ("table_name", "table", False),
            ("view_name", "view", False),
            ("table_notes", "table", True),
            ("view_notes", "view", True),
        ]
    )
    def test_search_matches_target_names_and_notes(self, name: str, target_type: str, match_notes: bool) -> None:
        target_factory = _table if target_type == "table" else _view
        target_field = "table" if target_type == "table" else "saved_query"
        target = target_factory(self.team, name="retention" if match_notes else "activation")
        matched = TableCertification.objects.for_team(self.team.id).create(
            team=self.team, notes="activation" if match_notes else "", **{target_field: target}
        )
        unrelated = target_factory(self.team, name="unrelated")
        TableCertification.objects.for_team(self.team.id).create(team=self.team, **{target_field: unrelated})

        response = self.client.get(self.url, {"search": "what is activation"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()["results"]] == [str(matched.id)]

    def _deny(self, resource: str, resource_id: str) -> None:
        deny_warehouse_object_to_member(
            self.organization, self.team, self.user, resource=resource, resource_id=resource_id
        )

    def _unreadable_target(self, target_type: str) -> dict[str, Any]:
        if target_type == "table":
            table = _table(self.team, "denied_source")
            self._deny("warehouse_table", str(table.id))
            return {"table": table}
        view = _view(self.team, "denied_view")
        self._deny("warehouse_view", str(view.id))
        if target_type == "view":
            return {"saved_query": view}
        view.table = _table(self.team, "denied_view")
        view.save()
        return {"table": view.table}

    @parameterized.expand([("table",), ("view",), ("backing_table_of_view",)])
    def test_list_hides_certifications_of_a_target_the_member_cannot_read(self, target_type: str) -> None:
        readable = TableCertification.objects.for_team(self.team.id).create(
            team=self.team, table=_table(self.team, "readable_source")
        )
        TableCertification.objects.for_team(self.team.id).create(team=self.team, **self._unreadable_target(target_type))

        response = self.client.get(self.url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()["results"]] == [str(readable.id)]

    def test_a_member_cannot_certify_the_backing_table_of_a_view_they_cannot_read(self) -> None:
        backing_table = self._unreadable_target("backing_table_of_view")["table"]

        response = self.client.post(self.url, {"table_id": str(backing_table.id)}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not TableCertification.objects.for_team(self.team.id).exists()

    @parameterized.expand([("certify", "post"), ("deprecate", "post"), ("destroy", "delete")])
    def test_a_member_cannot_review_a_certification_of_a_target_they_cannot_read(
        self, review_action: str, method: str
    ) -> None:
        table = _table(self.team, "denied_source")
        cert = TableCertification.objects.for_team(self.team.id).create(team=self.team, table=table)
        self._deny("warehouse_table", str(table.id))
        url = f"{self.url}{cert.id}/" if review_action == "destroy" else f"{self.url}{cert.id}/{review_action}/"

        response = getattr(self.client, method)(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        cert.refresh_from_db()
        assert cert.status == CertificationStatus.PROPOSED

    def test_create_and_certify(self) -> None:
        table = _table(self.team)
        created = self.client.post(self.url, {"table_id": str(table.id)}, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        cert_id = created.json()["id"]

        certified = self.client.post(f"{self.url}{cert_id}/certify/")
        assert certified.status_code == status.HTTP_200_OK
        assert certified.json()["status"] == CertificationStatus.CERTIFIED

    def test_propose_deprecation_and_settle(self) -> None:
        table = _table(self.team)
        created = self.client.post(
            self.url, {"table_id": str(table.id), "proposed_status": "deprecated"}, format="json"
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        body = created.json()
        assert body["status"] == CertificationStatus.PROPOSED
        assert body["proposed_status"] == CertificationStatus.DEPRECATED

        deprecated = self.client.post(f"{self.url}{body['id']}/deprecate/")
        assert deprecated.status_code == status.HTTP_200_OK
        assert deprecated.json()["status"] == CertificationStatus.DEPRECATED

    def test_create_rejects_invalid_proposed_status(self) -> None:
        table = _table(self.team)
        response = self.client.post(self.url, {"table_id": str(table.id), "proposed_status": "proposed"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_ambiguous_table_name_returns_409_with_candidates(self) -> None:
        # The conflict must render through the HTTP exception handler — a shape it can't
        # serialize turns every ambiguous propose into a 500 and hides the candidate ids
        # the caller needs to disambiguate.
        first = _table(self.team, name="dupe")
        second = _table(self.team, name="dupe")
        response = self.client.post(self.url, {"table_name": "dupe"}, format="json")
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        body = response.json()
        assert body["code"] == "catalog_conflict"
        assert "Multiple tables named 'dupe'" in body["detail"]
        assert {c["id"] for c in body["extra"]["candidates"]} == {str(first.id), str(second.id)}

    def test_duplicate_target_returns_409(self) -> None:
        table = _table(self.team)
        assert self.client.post(self.url, {"table_id": str(table.id)}, format="json").status_code == 201
        response = self.client.post(self.url, {"table_id": str(table.id)}, format="json")
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        body = response.json()
        assert body["code"] == "catalog_conflict"
        assert "already marked" in body["detail"]

    def test_certify_requires_approval_scope(self) -> None:
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id))
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["data_catalog:read", "data_catalog:write"],
        )
        self.client.logout()
        response = self.client.post(f"{self.url}{cert.id}/certify/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_revoke_requires_approval_scope(self) -> None:
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id))
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["data_catalog:read", "data_catalog:write"],
        )
        self.client.logout()

        response = self.client.delete(f"{self.url}{cert.id}/", HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert TableCertification.objects.for_team(self.team.id).filter(id=cert.id).exists()

    @parameterized.expand([("certify",), ("deprecate",), ("destroy",)])
    def test_approval_actions_require_base_catalog_scope(self, act: str) -> None:
        # data_catalog_approval:write alone must not grant access without base catalog read —
        # required_scopes replaces the viewset default, so the base scope has to be listed too.
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id))
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k",
            user=self.user,
            secure_value=hash_key_value(raw),
            scopes=["data_catalog_approval:write"],
        )
        self.client.logout()

        if act == "destroy":
            response = self.client.delete(f"{self.url}{cert.id}/", HTTP_AUTHORIZATION=f"Bearer {raw}")
        else:
            response = self.client.post(f"{self.url}{cert.id}/{act}/", HTTP_AUTHORIZATION=f"Bearer {raw}")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("table_with_read", "table", ["data_catalog:write", "warehouse_table:read"], status.HTTP_201_CREATED),
            ("table_without_read", "table", ["data_catalog:write"], status.HTTP_403_FORBIDDEN),
            ("table_wrong_read", "table", ["data_catalog:write", "warehouse_view:read"], status.HTTP_403_FORBIDDEN),
            ("view_with_read", "view", ["data_catalog:write", "warehouse_view:read"], status.HTTP_201_CREATED),
            ("view_without_read", "view", ["data_catalog:write"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_create_requires_selector_read_scope(
        self, _name: str, target_type: str, scopes: list[str], expected_status: int
    ) -> None:
        target = _table(self.team) if target_type == "table" else _view(self.team)
        selector = "table_id" if target_type == "table" else "saved_query_id"
        raw = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="k", user=self.user, secure_value=hash_key_value(raw), scopes=scopes)
        self.client.logout()

        response = self.client.post(
            self.url, {selector: str(target.id)}, format="json", HTTP_AUTHORIZATION=f"Bearer {raw}"
        )

        assert response.status_code == expected_status, response.content

    @parameterized.expand([("put",), ("patch",)])
    def test_update_methods_not_allowed(self, method: str) -> None:
        table = _table(self.team)
        cert = propose_certification(team=self.team, user=self.user, table_id=str(table.id), notes="original")

        response = getattr(self.client, method)(f"{self.url}{cert.id}/", {"notes": "changed"}, format="json")

        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        cert.refresh_from_db()
        assert cert.notes == "original"

    def test_rejects_malformed_uuid(self) -> None:
        response = self.client.post(self.url, {"table_id": "not-a-uuid"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "table_id"


class TestCertificationInputValidation(SimpleTestCase):
    @parameterized.expand([("table_id",), ("saved_query_id",)])
    def test_rejects_malformed_uuid(self, field: str) -> None:
        serializer = CertificationCreateSerializer(data={field: "not-a-uuid"})
        assert not serializer.is_valid()
        assert field in serializer.errors


class TestSerializedSchemaCertification(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        credential = DataWarehouseCredential.objects.create(access_key="key", access_secret="secret", team=self.team)
        self.warehouse_table = DataWarehouseTable.objects.create(
            name="stripe_customers",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="https://bucket.s3/data/*",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "schema_valid": True}},
        )
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="revenue_view",
            query={"kind": "HogQLQuery", "query": "select event from events limit 1"},
            columns={"event": "String"},
        )

    def _serialized_tables(self) -> dict:
        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team=self.team, team_id=self.team.pk, database=database)
        return database.serialize(context)

    @parameterized.expand(
        [("table", "stripe_customers", certify, "certified"), ("view", "revenue_view", deprecate, "deprecated")]
    )
    def test_settled_certification_serialized_on_schema(
        self, target_type: str, table_key: str, action, expected_status: str
    ) -> None:
        target_selector: dict[str, Any] = (
            {"table_id": str(self.warehouse_table.id)}
            if target_type == "table"
            else {"saved_query_id": str(self.view.id)}
        )
        action(
            propose_certification(team=self.team, user=self.user, notes="canonical source", **target_selector),
            self.user,
        )

        certification = self._serialized_tables()[table_key].certification

        assert certification is not None
        assert certification.status == expected_status
        assert certification.notes == "canonical source"
        assert certification.certified_by == self.user.email

    def test_proposed_certification_absent_from_schema(self) -> None:
        propose_certification(team=self.team, user=self.user, table_id=str(self.warehouse_table.id))

        tables = self._serialized_tables()

        assert tables["stripe_customers"].certification is None
        assert tables["revenue_view"].certification is None
