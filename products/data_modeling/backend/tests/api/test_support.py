import json
from uuid import uuid4

from posthog.test.base import APIBaseTest

from parameterized import parameterized
from rest_framework import status

from posthog.models import Organization, Team
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node, NodeType

URL = "/api/data_modeling_support/materialization_eligibility/"
SCOPE = "warehouse_view_support:read"


class TestMaterializationEligibilitySupportAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        other_org = Organization.objects.create(name="Customer org")
        self.customer_team = Team.objects.create(organization=other_org, name="Customer project")
        dag = DAG.objects.create(team=self.customer_team, name=f"posthog_{self.customer_team.id}")
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.customer_team,
            name="daily_counts",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
            },
        )
        Node.objects.create(
            team=self.customer_team, dag=dag, name="daily_counts", saved_query=self.view, type=NodeType.VIEW
        )

    def _key(self, scopes: list[str], **kwargs) -> str:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="test", secure_value=hash_key_value(token), scopes=scopes, **kwargs
        )
        self.client.logout()
        return token

    def _get(self, token: str | None = None, **params):
        headers = {"authorization": f"Bearer {token}"} if token else {}
        return self.client.get(URL, {"team_id": self.customer_team.pk, **params}, headers=headers)

    @parameterized.expand(
        [
            ("repeated_keys", lambda ids: ids),
            ("json_array_as_the_mcp_client_sends", lambda ids: json.dumps(ids)),
            ("comma_joined", lambda ids: ",".join(ids)),
        ]
    )
    def test_staff_check_views_of_a_project_they_are_not_a_member_of(self, _name: str, encode) -> None:
        unknown = uuid4()

        response = self._get(saved_query_ids=encode([str(self.view.id), str(unknown), str(unknown)]))

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["count"] == 1
        assert body["missing_saved_query_ids"] == [str(unknown)]
        [view] = body["results"]
        assert view["name"] == "daily_counts"
        assert view["standard"]["status"] == "eligible"
        assert view["incremental"]["status"] == "not_fully_checked"
        assert view["incremental"]["unchecked"]

    @parameterized.expand(
        [
            ("staff_key_with_the_support_scope", True, [SCOPE], False, status.HTTP_200_OK),
            ("staff_key_with_the_public_view_scope", True, ["warehouse_view:read"], False, status.HTTP_403_FORBIDDEN),
            ("staff_full_access_key", True, ["*"], False, status.HTTP_403_FORBIDDEN),
            ("non_staff_key_with_the_support_scope", False, [SCOPE], False, status.HTTP_403_FORBIDDEN),
            ("organization_scoped_key", True, [SCOPE], True, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_key_access(
        self, _name: str, is_staff: bool, scopes: list[str], organization_scoped: bool, expected: int
    ) -> None:
        self.user.is_staff = is_staff
        self.user.save()
        scoping = {"scoped_organizations": [str(self.organization.id)]} if organization_scoped else {}
        token = self._key(scopes, **scoping)

        response = self._get(token)

        assert response.status_code == expected, response.content

    def test_an_unknown_project_is_not_found(self) -> None:
        response = self.client.get(URL, {"team_id": self.customer_team.pk + 10_000})

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_non_staff_session_is_refused(self) -> None:
        self.user.is_staff = False
        self.user.save()

        assert self._get().status_code == status.HTTP_403_FORBIDDEN

    def test_a_key_in_the_query_string_is_refused(self) -> None:
        token = self._key([SCOPE])

        response = self.client.get(URL, {"team_id": self.customer_team.pk, "personal_api_key": token})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
