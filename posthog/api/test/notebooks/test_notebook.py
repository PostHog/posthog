import time_machine
from posthog.test.base import APIBaseTest, QueryMatchingTest, snapshot_postgres_queries
from unittest import mock

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.notebooks.backend.facade.content import build_markdown_notebook_content
from products.notebooks.backend.models import Notebook


class TestNotebooks(APIBaseTest, QueryMatchingTest):
    def created_activity(self, item_id: str, short_id: str) -> dict:
        return {
            "activity": "created",
            "created_at": mock.ANY,
            "detail": {
                "changes": None,
                "name": None,
                "short_id": short_id,
                "trigger": None,
                "type": None,
            },
            "item_id": item_id,
            "scope": "Notebook",
            "user": {
                "email": self.user.email,
                "first_name": self.user.first_name,
            },
        }

    def assert_notebook_activity(self, expected: list[dict]) -> None:
        activity_response = self.client.get(f"/api/projects/{self.team.id}/notebooks/activity")
        assert activity_response.status_code == status.HTTP_200_OK

        activity: list[dict] = activity_response.json()["results"]
        for item in activity:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)

        self.maxDiff = None
        assert activity == expected

    def test_empty_notebook_list(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/notebooks")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "count": 0,
            "next": None,
            "previous": None,
            "results": [],
        }

    def test_cannot_list_deleted_notebook(self) -> None:
        notebook_one = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={}).json()
        notebook_two = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={}).json()
        notebook_three = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={}).json()

        self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{notebook_two['short_id']}",
            data={"deleted": True},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/notebooks")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2
        assert [n["short_id"] for n in response.json()["results"]] == [
            notebook_three["short_id"],
            notebook_one["short_id"],
        ]

    @parameterized.expand(
        [
            ("without_content", None, None, ""),
            (
                "with_rich_text_content",
                {
                    "type": "doc",
                    "content": [
                        {"type": "heading", "attrs": {"level": 1}, "content": [{"type": "text", "text": "Test"}]},
                        {"type": "paragraph", "content": [{"type": "text", "text": "Body"}]},
                    ],
                },
                "Test Body",
                "# Test\n\nBody",
            ),
            (
                "with_markdown_content_and_stale_text",
                build_markdown_notebook_content("# Test\n\nBody"),
                "stale search text",
                "# Test\n\nBody",
            ),
        ]
    )
    def test_create_a_notebook(self, _, content: dict | None, text_content: str | None, expected_markdown: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            data={"content": content, "text_content": text_content},
        )
        assert response.status_code == status.HTTP_201_CREATED
        response_json = response.json()
        assert response_json == {
            "id": response_json["id"],
            "short_id": response_json["short_id"],
            "content": build_markdown_notebook_content(expected_markdown),
            "text_content": expected_markdown,
            "title": None,
            "version": 0,
            "created_at": response_json["created_at"],
            "created_by": response_json["created_by"],
            "deleted": False,
            "last_modified_at": response_json["last_modified_at"],
            "last_modified_by": response_json["last_modified_by"],
            "user_access_level": "manager",
            "parent_resource": None,
            "variables": None,
        }

        self.assert_notebook_activity(
            [
                self.created_activity(item_id=response_json["short_id"], short_id=response_json["short_id"]),
            ],
        )

    @parameterized.expand(
        [
            ("legacy_rich_text", {"some": "kind", "of": "tip", "tap": "content"}, None),
            ("markdown_notebook", build_markdown_notebook_content("# Test\n\nBody"), "# Test\n\nBody"),
        ]
    )
    def test_gets_notebook_markdown_by_shortid(self, _, content: dict, expected_markdown: str | None) -> None:
        # Seeded through the ORM, because the create endpoint converts rich text and the legacy case needs a legacy notebook.
        notebook = Notebook.objects.create(team=self.team, content=content, created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/markdown")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"markdown": expected_markdown}

    def test_gets_individual_notebook_by_shortid(self) -> None:
        create_response = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={})
        response = self.client.get(f"/api/projects/{self.team.id}/notebooks/{create_response.json()['short_id']}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["short_id"] == create_response.json()["short_id"]

    @snapshot_postgres_queries
    def test_updates_notebook(self) -> None:
        response = self.client.post(f"/api/projects/{self.team.id}/notebooks/", data={})
        assert response.status_code == status.HTTP_201_CREATED
        response_json = response.json()
        assert "short_id" in response_json
        short_id = response_json["short_id"]

        with time_machine.travel("2022-01-02", tick=False):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/notebooks/{short_id}",
                {
                    "content": {"some": "updated content"},
                    "version": response_json["version"],
                    "title": "New title",
                },
            )

        assert response.json()["short_id"] == short_id
        assert response.json()["content"] == {"some": "updated content"}
        assert response.json()["last_modified_at"] == "2022-01-02T00:00:00Z"

        self.assert_notebook_activity(
            [
                self.created_activity(item_id=response.json()["short_id"], short_id=response.json()["short_id"]),
                {
                    "activity": "updated",
                    "created_at": mock.ANY,
                    "detail": {
                        "changes": [
                            {
                                "action": "created",
                                "after": "New title",
                                "before": None,
                                "field": "title",
                                "type": "Notebook",
                            },
                            {
                                "action": "changed",
                                "after": {"some": "updated content"},
                                "before": build_markdown_notebook_content(""),
                                "field": "content",
                                "type": "Notebook",
                            },
                            {
                                "action": "changed",
                                "after": 1,
                                "before": 0,
                                "field": "version",
                                "type": "Notebook",
                            },
                        ],
                        "name": "New title",
                        "short_id": response.json()["short_id"],
                        "trigger": None,
                        "type": None,
                    },
                    "item_id": response.json()["short_id"],
                    "scope": "Notebook",
                    "user": {
                        "email": self.user.email,
                        "first_name": self.user.first_name,
                    },
                },
            ],
        )

    def test_cannot_change_short_id(self) -> None:
        notebook = self.client.post(f"/api/projects/{self.team.id}/notebooks/", data={}).json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{notebook['short_id']}",
            {"short_id": "something else", "version": notebook["version"]},
        )
        # out of the box this is accepted _and_ ignored 🤷‍♀️
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["short_id"] == notebook["short_id"]

    def test_create_notebook_unwraps_insight_viz_node_wrapping_sql_chart(self) -> None:
        # Real-world bug: AI agents constructing notebook JSON via the MCP API have wrapped
        # SQL charts in an InsightVizNode shell. The notebook then renders blank because the
        # frontend treats it as an insight viz and chokes on the inner DataVisualizationNode.
        # The server should auto-unwrap to the correct top-level DataVisualizationNode.
        bad_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-query",
                    "attrs": {
                        "nodeId": "n1",
                        "query": {
                            "kind": "InsightVizNode",
                            "source": {
                                "kind": "DataVisualizationNode",
                                "source": {"kind": "HogQLQuery", "query": "SELECT 1"},
                                "display": "ActionsBar",
                            },
                        },
                    },
                },
            ],
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            data={"content": bad_content},
        )
        assert response.status_code == status.HTTP_201_CREATED
        stored_markdown = response.json()["content"]["content"][0]["attrs"]["markdown"]
        assert "InsightVizNode" not in stored_markdown
        assert (
            '{"kind":"DataVisualizationNode","source":{"kind":"HogQLQuery","query":"SELECT 1"},"display":"ActionsBar"}'
            in stored_markdown
        )

    @parameterized.expand(
        [
            (
                "insight_viz_wrapping_unknown_kind",
                {
                    "type": "doc",
                    "content": [
                        {
                            "type": "ph-query",
                            "attrs": {
                                "nodeId": "n1",
                                "query": {"kind": "InsightVizNode", "source": {"kind": "DefinitelyNotAQuery"}},
                            },
                        },
                    ],
                },
                "DefinitelyNotAQuery",
            ),
            (
                "rich_text_that_cannot_convert",
                {
                    "type": "doc",
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": "x", "marks": 1}]}],
                },
                "cannot be stored as a markdown notebook",
            ),
            (
                "markdown_over_the_cell_limit",
                build_markdown_notebook_content(
                    "\n\n".join(f'<SQLV2 nodeId="s{i}" code="select 1" />' for i in range(51))
                ),
                "limit of 50 cells",
            ),
        ]
    )
    def test_create_notebook_rejects_invalid_content(self, _, bad_content: dict, expected_detail: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            data={"content": bad_content},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["attr"] == "content"
        assert expected_detail in body["detail"]
        assert not Notebook.objects.filter(team=self.team).exists()

    def test_update_notebook_normalizes_invalid_query_node(self) -> None:
        create = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={})
        short_id = create.json()["short_id"]
        version = create.json()["version"]

        bad_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-query",
                    "attrs": {
                        "nodeId": "n1",
                        "query": {
                            "kind": "InsightVizNode",
                            "source": {"kind": "HogQLQuery", "query": "SELECT 1"},
                        },
                    },
                },
            ],
        }
        response = self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{short_id}",
            {"content": bad_content, "version": version},
        )
        assert response.status_code == status.HTTP_200_OK
        stored_query = response.json()["content"]["content"][0]["attrs"]["query"]
        assert stored_query == {
            "kind": "DataVisualizationNode",
            "source": {"kind": "HogQLQuery", "query": "SELECT 1"},
        }

    def test_listing_does_not_leak_between_teams(self) -> None:
        another_team = Team.objects.create(organization=self.organization)
        another_user = User.objects.create_and_join(self.organization, "other@example.com", password="")

        self.client.force_login(another_user)
        response = self.client.post(f"/api/projects/{another_team.id}/notebooks", data={})
        assert response.status_code == status.HTTP_201_CREATED

        self.client.force_login(self.user)
        response = self.client.post(f"/api/projects/{self.team.id}/notebooks", data={})
        assert response.status_code == status.HTTP_201_CREATED
        this_team_notebook_short_id = response.json()["short_id"]

        response = self.client.get(f"/api/projects/{self.team.id}/notebooks")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["short_id"] == this_team_notebook_short_id

    def test_listing_does_not_return_internal_visibility(self) -> None:
        Notebook.objects.create(team=self.team, visibility=Notebook.Visibility.INTERNAL)
        default_visibility_notebook = Notebook.objects.create(team=self.team, visibility=Notebook.Visibility.DEFAULT)

        response = self.client.get(f"/api/projects/{self.team.id}/notebooks")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["short_id"] == default_visibility_notebook.short_id

    def test_creating_does_not_leak_between_teams(self) -> None:
        another_org = Organization.objects.create(name="other org")
        another_team = Team.objects.create(organization=another_org)

        self.client.force_login(self.user)
        response = self.client.post(f"/api/projects/{another_team.id}/notebooks", data={})
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_patching_does_not_leak_between_teams(self) -> None:
        another_org = Organization.objects.create(name="other org")
        another_team = Team.objects.create(organization=another_org)
        another_user = User.objects.create_and_join(another_org, "other@example.com", password="")

        self.client.force_login(another_user)
        response = self.client.post(f"/api/projects/{another_team.id}/notebooks", data={})
        assert response.status_code == status.HTTP_201_CREATED

        self.client.force_login(self.user)
        response = self.client.patch(
            f"/api/projects/{another_team.id}/notebooks/{response.json()['short_id']}",
            data={"content": {"something": "here"}},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_recording_comments_scoped_to_current_project(self) -> None:
        recording_id = "rec_123"
        notebook_content = {
            "content": [
                {"type": "ph-recording", "attrs": {"id": recording_id}},
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "attrs": {
                                "sessionRecordingId": recording_id,
                                "playbackTime": 42,
                            }
                        },
                        {"text": "a]comment"},
                    ],
                },
            ]
        }

        another_org = Organization.objects.create(name="other org")
        another_team = Team.objects.create(organization=another_org)
        Notebook.objects.create(
            team=another_team,
            title="Another notebook",
            content=notebook_content,
            text_content=f"recording:{recording_id}",
            created_by=User.objects.create_and_join(another_org, "other@example.com", password=""),
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/notebooks/recording_comments",
            data={"recording_id": recording_id},
        )
        assert response.status_code == 200
        assert response.json()["results"] == []

    def test_recording_comments_hide_notebooks_without_access(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        recording_id = "rec_123"
        content = {
            "content": [
                {"type": "ph-recording", "attrs": {"id": recording_id}},
                {
                    "type": "paragraph",
                    "content": [
                        {"attrs": {"sessionRecordingId": recording_id, "playbackTime": 42}},
                        {"text": "a comment"},
                    ],
                },
            ]
        }
        owner = User.objects.create_and_join(self.organization, "owner@example.com", password="")
        visible = Notebook.objects.create(
            team=self.team, title="Visible", content=content, text_content=f"recording:{recording_id}", created_by=owner
        )
        restricted = Notebook.objects.create(
            team=self.team,
            title="Restricted",
            content=content,
            text_content=f"recording:{recording_id}",
            created_by=owner,
        )
        AccessControl.objects.create(
            team=self.team, resource="notebook", resource_id=str(restricted.id), access_level="none"
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/notebooks/recording_comments",
            data={"recording_id": recording_id},
        )

        assert response.status_code == 200
        assert [comment["notebookShortId"] for comment in response.json()["results"]] == [visible.short_id]

    def test_responds_not_modified_if_versions_match(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            data={"content": {}, "text_content": ""},
        )
        assert response.status_code == status.HTTP_201_CREATED

        response = self.client.get(
            f"/api/projects/{self.team.id}/notebooks/{response.json()['short_id']}",
            headers={"if-none-match": response.json()["version"]},
        )

        assert response.status_code == status.HTTP_304_NOT_MODIFIED

    def test_create_notebook_in_specific_folder(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {
                "title": "My Notebook in folder",
                "_create_in_folder": "Notebooks/Special Team Folder",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        notebook_short_id = response.json()["short_id"]

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(team=self.team, ref=notebook_short_id, type="notebook").first()
        assert fs_entry is not None
        assert "Notebooks/Special Team Folder" in fs_entry.path

    def test_create_notebook_with_custom_short_id(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {"title": "From Artifact", "short_id": "abcd"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["short_id"] == "abcd"

        notebook = Notebook.objects.get(team=self.team, short_id="abcd")
        assert notebook.title == "From Artifact"

    def test_create_notebook_without_short_id_auto_generates(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {"title": "Auto ID"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert len(response.json()["short_id"]) > 0

    @parameterized.expand(
        [
            ("accessible", False, False, "unique", status.HTTP_200_OK),
            ("inaccessible", False, True, "invalid_input", status.HTTP_403_FORBIDDEN),
            ("deleted", True, False, "invalid_input", status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_create_notebook_rejects_duplicate_short_id_without_changing_existing_notebook(
        self, _name, deleted, denied, expected_code, retrieve_status
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        notebook = Notebook.objects.create(team=self.team, short_id="reportA", title="Original report", deleted=deleted)
        if denied:
            AccessControl.objects.create(
                team=self.team, resource="notebook", resource_id=str(notebook.id), access_level="none"
            )
        assert (
            self.client.get(f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}").status_code
            == retrieve_status
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {"title": "Replacement report", "short_id": notebook.short_id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == expected_code
        assert response.json()["attr"] == "short_id"
        notebook.refresh_from_db()
        assert notebook.title == "Original report"
        assert Notebook.objects.filter(team=self.team, short_id=notebook.short_id).count() == 1

    def test_create_notebook_allows_short_id_used_in_another_team(self):
        other_team = Team.objects.create(organization=self.organization)
        Notebook.objects.create(team=other_team, short_id="reportA", title="Other report")

        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {"title": "New report", "short_id": "reportA"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert Notebook.objects.get(team=self.team, short_id="reportA").title == "New report"

    @parameterized.expand(
        [
            ("too long", "a" * 13),
            ("non alphanumeric", "ab-cd!"),
        ]
    )
    def test_create_notebook_rejects_invalid_short_id(self, _name, bad_id):
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks",
            {"title": "Bad ID", "short_id": bad_id},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestNotebookVariables(APIBaseTest):
    def setUp(self):
        super().setUp()
        response = self.client.post(f"/api/projects/{self.team.id}/notebooks/", {"content": None})
        self.short_id = response.json()["short_id"]
        self.url = f"/api/projects/{self.team.id}/notebooks/{self.short_id}"

    def test_variables_round_trip(self):
        # The bar reads what it saved, so a shape the serializer drops on the way out would show
        # the user an empty bar after a reload.
        variables = [
            {"name": "country", "type": "string", "value": "US"},
            {"name": "lookback_days", "type": "number", "value": 30},
        ]
        response = self.client.patch(self.url, {"variables": variables})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["variables"] == variables
        assert self.client.get(self.url).json()["variables"] == variables

    def test_a_notebook_without_variables_reads_as_null(self):
        assert self.client.get(self.url).json()["variables"] is None

    @parameterized.expand(
        [
            # A SQL cell reads the name as `{name}` and a Python cell as a global, so only a
            # plain identifier can ever resolve.
            ("a hyphen", "look-back"),
            ("a leading digit", "7days"),
            ("a space", "look back"),
            # HogQL injects its own {filters}, so a variable of that name could never be read.
            ("the reserved filters name", "filters"),
        ]
    )
    def test_rejects_an_unusable_name(self, _name: str, variable_name: str) -> None:
        response = self.client.patch(self.url, {"variables": [{"name": variable_name, "type": "string", "value": "x"}]})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_rejects_duplicate_names(self):
        # A Python cell reads variables out of one namespace, so a duplicate would make which
        # value binds depend on ordering.
        response = self.client.patch(
            self.url,
            {
                "variables": [
                    {"name": "country", "type": "string", "value": "US"},
                    {"name": "country", "type": "string", "value": "DE"},
                ]
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "unique" in str(response.json())
