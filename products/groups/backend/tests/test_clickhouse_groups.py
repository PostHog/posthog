import json
import base64
import contextlib
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    create_person_id_override_by_distinct_id,
    snapshot_clickhouse_queries,
)
from unittest import mock
from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError
from django.test import SimpleTestCase
from django.utils.timezone import now

import orjson
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query

from posthog.constants import GROUP_TYPES_LIMIT, AvailableFeature, GroupTypeIndex
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.group.group import Group
from posthog.models.group.util import ListGroupsResult, create_group, list_groups, raw_create_group_ch
from posthog.models.group_type_mapping import (
    GROUP_TYPES_CACHE_KEY_PREFIX,
    GROUP_TYPES_STALE_CACHE_KEY_PREFIX,
    get_group_type_mapping_instance,
    get_group_types_for_project,
    update_group_type_mapping_fields,
)
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.team.team import Team
from posthog.personhog_client.fake_client import fake_personhog_client
from posthog.test.persons import create_group_type_mapping, create_person
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.dashboards.backend.facade.testing import dashboard_ids
from products.event_definitions.backend.facade.enums import PropertyDefinitionType, PropertyType
from products.event_definitions.backend.facade.testing import create_property_definition, find_property_definitions
from products.event_definitions.backend.models import PropertyDefinition
from products.groups.backend.facade.api import create_group_type_detail_dashboard
from products.groups.backend.presentation.views import (
    GroupsTypesViewSet,
    GroupTypeMetadataUpdateRequestSerializer,
    _decode_groups_cursor,
    _encode_groups_cursor,
)
from products.notebooks.backend.facade.content import convert_notebook_content_to_markdown, is_markdown_notebook_content
from products.notebooks.backend.models import Notebook, ResourceNotebook
from products.product_analytics.backend.facade.models import Insight

PATH = "products.groups.backend.presentation.views"


def typed_group_type_index(value: int) -> GroupTypeIndex:
    return cast(GroupTypeIndex, value)


class GroupsViewSetTestCase(ClickhouseTestMixin, APIBaseTest):
    def _assert_group_activity_records_group_type(self, group_type_index: int) -> None:
        entries = ActivityLog.objects.filter(team_id=self.team.id, scope="Group")
        self.assertTrue(entries.exists())
        for entry in entries:
            assert isinstance(entry.detail, dict)
            self.assertEqual(entry.detail["context"], {"group_type_index": group_type_index})

    maxDiff = None

    @time_machine.travel("2021-05-02", tick=False)
    def test_groups_list(self):
        with time_machine.travel("2021-05-01", tick=False):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key="org:5",
                properties={"industry": "finance", "name": "Mr. Krabs"},
            )
        with time_machine.travel("2021-05-02", tick=False):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key="org:6",
                properties={"industry": "technology"},
            )
        create_group(
            team_id=self.team.pk,
            group_type_index=1,
            group_key="company:1",
            properties={"name": "Plankton"},
        )

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0").json()
        self.assertEqual(
            response_data,
            {
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created_at": "2021-05-02T00:00:00Z",
                        "group_key": "org:6",
                        "group_properties": {"industry": "technology"},
                        "group_type_index": 0,
                    },
                    {
                        "created_at": "2021-05-01T00:00:00Z",
                        "group_key": "org:5",
                        "group_properties": {
                            "industry": "finance",
                            "name": "Mr. Krabs",
                        },
                        "group_type_index": 0,
                    },
                ],
            },
        )
        response_data = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0&search=Krabs").json()
        self.assertEqual(
            response_data,
            {
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created_at": "2021-05-01T00:00:00Z",
                        "group_key": "org:5",
                        "group_properties": {
                            "industry": "finance",
                            "name": "Mr. Krabs",
                        },
                        "group_type_index": 0,
                    },
                ],
            },
        )

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0&search=org:5").json()
        self.assertEqual(
            response_data,
            {
                "next": None,
                "previous": None,
                "results": [
                    {
                        "created_at": "2021-05-01T00:00:00Z",
                        "group_key": "org:5",
                        "group_properties": {
                            "industry": "finance",
                            "name": "Mr. Krabs",
                        },
                        "group_type_index": 0,
                    },
                ],
            },
        )

    @time_machine.travel("2021-05-02", tick=False)
    def test_groups_list_no_group_type(self):
        response_data = self.client.get(f"/api/projects/{self.team.id}/groups/").json()
        self.assertEqual(
            response_data,
            {
                "type": "validation_error",
                "attr": "group_type_index",
                "code": "invalid_input",
                "detail": mock.ANY,
            },
        )

    def test_retrieve_group_wrong_group_type_index(self):
        group = create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="key",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/find?group_type_index=1&group_key={group.group_key}"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, "Should return 404 Not Found")

    def test_retrieve_group_wrong_group_key(self):
        group = create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="key",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/find?group_type_index={group.group_type_index}&group_key=wrong_key"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, "Should return 404 Not Found")

    def test_find_missing_group_key(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index=0")
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=False)
    def test_retrieve_group_crm_disabled(self, _):
        index: GroupTypeIndex = 0
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, "Should return 200 OK")
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": key,
                "group_properties": {"industry": "finance", "name": "Mr. Krabs"},
                "group_type_index": index,
                "notebook": None,
            },
        )
        self.assertFalse(ResourceNotebook.objects.filter(group=group.id).exists())
        self.assertEqual(0, Notebook.objects.filter(team=self.team).count())

    @time_machine.travel("2021-05-02", tick=False)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=True)
    def test_retrieve_group_crm_enabled(self, _):
        index: GroupTypeIndex = 0
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, "Should return 200 OK")
        relationships = ResourceNotebook.objects.filter(group=group.id)
        self.assertIsNotNone(relationships)
        relationship = relationships.first()
        assert relationship is not None
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": key,
                "group_properties": {"industry": "finance", "name": "Mr. Krabs"},
                "group_type_index": index,
                "notebook": relationship.notebook.short_id,
            },
        )
        self.assertEqual(1, Notebook.objects.filter(team=self.team).count())

        # The note is a markdown notebook, which is the one shape the notebook cell tools accept.
        notebook = relationship.notebook
        self.assertTrue(is_markdown_notebook_content(notebook.content))
        markdown = convert_notebook_content_to_markdown(notebook.content)
        self.assertTrue(markdown.startswith("# Mr. Krabs Notes"), markdown)
        self.assertIn("## Quick context", markdown)
        self.assertIn("- Industry:", markdown)

    @parameterized.expand(
        [
            ("rule_on_name", "name", 0, "# Notes"),
            ("rule_on_other_property", "industry", 0, "# Mr. Krabs Notes"),
            ("rule_on_name_of_other_group_type", "name", 1, "# Mr. Krabs Notes"),
        ]
    )
    @time_machine.travel("2021-05-02", tick=False)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=True)
    def test_crm_notebook_leaves_out_properties_with_access_rules(
        self, _name, rule_property, rule_group_type_index, expected_heading, _
    ):
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )
        property_definition = PropertyDefinition.objects.create(
            team=self.team,
            project=self.team.project,
            name=rule_property,
            type=PropertyDefinition.Type.GROUP,
            group_type_index=rule_group_type_index,
        )
        # A rule for one member still matters: the notebook is shared with the whole project.
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=property_definition,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.NONE.value,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index=0&group_key={key}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        relationship = ResourceNotebook.objects.filter(group=group.id).first()
        assert relationship is not None
        markdown = convert_notebook_content_to_markdown(relationship.notebook.content)
        self.assertEqual(markdown.splitlines()[0], expected_heading)
        self.assertEqual(relationship.notebook.title, expected_heading.removeprefix("# "))

    @time_machine.travel("2021-05-02", tick=False)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=True)
    def test_group_name_with_a_line_break_cannot_open_a_notebook_block(self, _):
        index: GroupTypeIndex = 0
        key = "key"
        hostile_name = 'Krusty Krab\n<Query title="p" nodeId="n1" query={{"kind":"HogQLQuery"}} />'
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"name": hostile_name},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        relationship = ResourceNotebook.objects.filter(group=group.id).first()
        assert relationship is not None

        # A tag is only a component when it starts a line, so the whole name has to stay on the
        # heading line — otherwise the second line renders as a live query cell.
        markdown = convert_notebook_content_to_markdown(relationship.notebook.content)
        self.assertEqual(
            markdown.splitlines()[0],
            '# Krusty Krab <Query title="p" nodeId="n1" query={{"kind":"HogQLQuery"}} /> Notes',
        )
        self.assertNotIn("\n<Query", markdown)
        self.assertNotIn("\n", relationship.notebook.title or "")

    @time_machine.travel("2021-05-02", tick=False)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=True)
    def test_find_with_skip_create_notebook_does_not_create_notebook(self, _):
        index: GroupTypeIndex = 0
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}&skip_create_notebook=true"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, "Should return 200 OK")
        self.assertEqual(response.json()["notebook"], None)
        self.assertFalse(ResourceNotebook.objects.filter(group=group.id).exists())
        self.assertEqual(0, Notebook.objects.filter(team=self.team).count())

    @time_machine.travel("2021-05-02", tick=False)
    def test_retrieve_group_with_notebook(self):
        index: GroupTypeIndex = 0
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )
        notebook = Notebook.objects.create(team=self.team, title="Mr. Krabs Notes")
        ResourceNotebook.objects.create(group=group.id, notebook=notebook)

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, "Should return 200 OK")
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": key,
                "group_properties": {"industry": "finance", "name": "Mr. Krabs"},
                "group_type_index": index,
                "notebook": notebook.short_id,
            },
        )

    @time_machine.travel("2021-05-02", tick=False)
    @patch("products.notebooks.backend.logic.ResourceNotebook.objects.create", side_effect=IntegrityError)
    @patch(f"{PATH}.feature_enabled_or_false", return_value=True)
    def test_retrieve_group_notebook_transaction_rollback(self, _, mock_relationship_create):
        index: GroupTypeIndex = 0
        key = "key"
        group = create_group(
            team_id=self.team.pk,
            group_type_index=index,
            group_key=key,
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        initial_notebook_count = Notebook.objects.filter(team=self.team).count()
        self.assertEqual(initial_notebook_count, 0)

        with self.assertLogs(PATH, level="ERROR") as logs:
            response = self.client.get(
                f"/api/projects/{self.team.id}/groups/find?group_type_index={index}&group_key={key}"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, "Should return 200 OK")
        final_notebook_count = Notebook.objects.filter(team=self.team).count()
        self.assertEqual(final_notebook_count, initial_notebook_count, "Notebook creation should be rolled back")
        self.assertFalse(ResourceNotebook.objects.filter(group=group.id).exists())
        mock_relationship_create.assert_called_once()
        self.assertEqual(len(logs.records), 1)
        log = logs.records[0]
        message = cast(dict[str, Any], log.msg)
        self.assertEqual(message["group_key"], key)
        self.assertEqual(message["group_type_index"], index)
        self.assertEqual(message["team_id"], self.team.pk)
        self.assertEqual(message["event"], "Group notebook creation failed")

    @time_machine.travel("2021-05-02", tick=False)
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_missing_group_properties(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group_key = "1234"

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups",
            {
                "group_key": group_key,
                "group_type_index": group_type_mapping.group_type_index,
                "group_properties": None,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": group_key,
                "group_properties": {},
                "group_type_index": group_type_mapping.group_type_index,
            },
        )
        mock_capture.assert_called_once()

    @time_machine.travel("2021-05-02", tick=False)
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    @pytest.mark.flaky(reruns=2)
    def test_create_group(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group_properties = {"name": "Group Name", "industry": "finance"}
        group_key = "1234"

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups",
            {
                "group_key": group_key,
                "group_type_index": group_type_mapping.group_type_index,
                "group_properties": group_properties,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": group_key,
                "group_properties": group_properties,
                "group_type_index": 0,
            },
        )
        hogql_response = execute_hogql_query(
            parse_select(
                """
                select properties
                from groups
                where index = {index}
                  and key = {key}
                """,
                placeholders={
                    "index": ast.Constant(value=group_type_mapping.group_type_index),
                    "key": ast.Constant(value=group_key),
                },
            ),
            self.team,
        )
        self.assertEqual(hogql_response.results, [(json.dumps(group_properties),)])
        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$groupidentify",
            event_source="ee_ch_views_groups",
            distinct_id=str(self.team.uuid),
            timestamp=mock.ANY,
            properties={
                "$group_type": group_type_mapping.group_type,
                "$group_key": group_key,
                "$group_set": group_properties,
            },
            process_person_profile=False,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key={group_key}&group_type_index=0",
        )

        self.assertEqual(response.status_code, 200)
        property_definitions = {
            definition.name: definition
            for definition in find_property_definitions(
                team_id=self.team.id, type=PropertyDefinitionType.GROUP, group_type_index=0
            )
        }
        self.assertEqual(len(property_definitions), 2)
        name_prop = property_definitions["name"]
        self.assertEqual(name_prop.property_type, "String")
        self.assertFalse(name_prop.is_numerical)

        industry_prop = property_definitions["industry"]
        self.assertEqual(industry_prop.property_type, "String")
        self.assertFalse(industry_prop.is_numerical)

        results = response.json()["results"]
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertEqual(result["activity"], "create_group")
            self.assertEqual(result["scope"], "Group")
            self.assertEqual(result["detail"]["changes"][0]["action"], "created")
            self.assertIsNone(result["detail"]["changes"][0]["before"])
            prop_name = result["detail"]["name"]
            self.assertEqual(result["detail"]["changes"][0]["after"], group_properties[prop_name])
        self._assert_group_activity_records_group_type(0)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_duplicated_group_key(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group_key = "1234"
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key=group_key,
            properties={},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups",
            {
                "group_key": group_key,
                "group_type_index": 0,
                "group_properties": {},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "A group with this key already exists",
                "attr": "detail",
            },
        )
        mock_capture.assert_not_called()

    @parameterized.expand(
        [
            ("found_by_pre_check", False, 0),
            ("created_after_pre_check", True, 1),
        ]
    )
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_duplicated_group_key_via_personhog(
        self, _name, raced_past_pre_check, expected_create_calls, mock_capture
    ):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        pre_check = (
            mock.patch("products.groups.backend.presentation.views.get_group_by_key", return_value=None)
            if raced_past_pre_check
            else contextlib.nullcontext()
        )

        with fake_personhog_client() as fake, pre_check:
            fake.add_group(team_id=self.team.pk, group_type_index=0, group_key="dup-key-ph", id=1)

            response = self.client.post(
                f"/api/projects/{self.team.id}/groups",
                {"group_key": "dup-key-ph", "group_type_index": 0, "group_properties": {}},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "A group with this key already exists")
        create_calls = [c for c in fake.calls if c.method == "create_group"]
        self.assertEqual(len(create_calls), expected_create_calls)
        mock_capture.assert_not_called()

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_missing_group_key(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups",
            {
                "group_key": None,
                "group_type_index": group_type_mapping.group_type_index,
                "group_properties": {},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": "group_key",
                "code": "null",
                "detail": "This field may not be null.",
                "type": "validation_error",
            },
        )
        mock_capture.assert_not_called()

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_missing_group_type_index(self, mock_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups",
            {
                "group_key": "foo",
                "group_type_index": None,
                "group_properties": {},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": "group_type_index",
                "code": "null",
                "detail": "This field may not be null.",
                "type": "validation_error",
            },
        )
        mock_capture.assert_not_called()

    @time_machine.travel("2021-05-02", tick=False)
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_group_property_crud_add_success(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group = create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"name": "Mr. Krabs"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:55",
            properties={"name": "Mr. Krabs"},
        )

        with time_machine.travel("2021-05-02T00:00:01Z", tick=False):
            response = self.client.post(
                f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
                {"key": "industry", "value": "technology"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": "org:5",
                "group_properties": {"industry": "technology", "name": "Mr. Krabs"},
                "group_type_index": 0,
            },
        )

        hogql_response = execute_hogql_query(
            parse_select(
                """
                select properties
                from groups
                where index = {index}
                  and key = {key}
                """,
                placeholders={
                    "index": ast.Constant(value=group.group_type_index),
                    "key": ast.Constant(value=group.group_key),
                },
            ),
            self.team,
        )
        self.assertEqual(hogql_response.results, [('{"name": "Mr. Krabs", "industry": "technology"}',)])

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$groupidentify",
            event_source="ee_ch_views_groups",
            distinct_id=str(self.team.uuid),
            timestamp=mock.ANY,
            properties={
                "$group_type": group_type_mapping.group_type,
                "$group_key": group.group_key,
                "$group_set": {"industry": "technology"},
            },
            process_person_profile=False,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key=org:5&group_type_index=0",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.json())
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["activity"], "create_property")
        self.assertEqual(response.json()["results"][0]["scope"], "Group")
        self.assertEqual(response.json()["results"][0]["item_id"], str(group.pk))
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["type"], "Group")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["action"], "created")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["before"], None)
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["after"], "technology")
        self._assert_group_activity_records_group_type(0)

    @time_machine.travel("2021-05-02", tick=False)
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_group_property_crud_update_success(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group = create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        with time_machine.travel("2021-05-02T00:00:01Z", tick=False):
            response = self.client.post(
                f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
                {"key": "industry", "value": "technology"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": "org:5",
                "group_properties": {"industry": "technology", "name": "Mr. Krabs"},
                "group_type_index": 0,
            },
        )

        hogql_response = execute_hogql_query(
            parse_select(
                """
                select properties
                from groups
                where index = {index}
                  and key = {key}
                """,
                placeholders={
                    "index": ast.Constant(value=group.group_type_index),
                    "key": ast.Constant(value=group.group_key),
                },
            ),
            self.team,
        )
        # Check properties regardless of JSON key order
        self.assertEqual(len(hogql_response.results), 1)
        self.assertEqual(len(hogql_response.results[0]), 1)
        self.assertEqual(orjson.loads(hogql_response.results[0][0]), {"name": "Mr. Krabs", "industry": "technology"})

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$groupidentify",
            event_source="ee_ch_views_groups",
            distinct_id=str(self.team.uuid),
            timestamp=mock.ANY,
            properties={
                "$group_type": group_type_mapping.group_type,
                "$group_key": group.group_key,
                "$group_set": {"industry": "technology"},
            },
            process_person_profile=False,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key=org:5&group_type_index=0",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.json())
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["activity"], "update_property")
        self.assertEqual(response.json()["results"][0]["scope"], "Group")
        self.assertEqual(response.json()["results"][0]["item_id"], str(group.pk))
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["type"], "Group")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["action"], "changed")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["before"], "finance")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["after"], "technology")
        self._assert_group_activity_records_group_type(0)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_group_property_update_reuses_definition_from_another_environment(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance"},
        )
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        existing = create_property_definition(
            team_id=sibling_team.id,
            project_id=self.team.project_id,
            name="industry",
            type=PropertyDefinitionType.GROUP,
            group_type_index=0,
            property_type=PropertyType.Numeric,
            is_numerical=True,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
            {"key": "industry", "value": "technology"},
        )

        self.assertEqual(response.status_code, 200)
        definitions = find_property_definitions(
            project_id=self.team.project_id, name="industry", type=PropertyDefinitionType.GROUP
        )
        self.assertEqual(
            [(d.id, d.team_id, d.group_type_index, d.property_type, d.is_numerical) for d in definitions],
            [(existing.id, sibling_team.pk, 0, "String", False)],
        )

    @time_machine.travel("2021-05-02", tick=False)
    def test_group_property_crud_update_missing_key(self):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
            {"value": "technology"},
        )
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    def test_group_property_crud_update_invalid_group_key(self):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:0&group_type_index=0",
            {"key": "industry", "value": "technology"},
        )
        self.assertEqual(response.status_code, 404)

    @time_machine.travel("2021-05-02", tick=False)
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_group_property_crud_delete_success(self, mock_capture):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group = create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        with time_machine.travel("2021-05-02T00:00:01Z", tick=False):
            response = self.client.post(
                f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:5&group_type_index=0",
                {"$unset": "industry"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "created_at": "2021-05-02T00:00:00Z",
                "group_key": "org:5",
                "group_properties": {"name": "Mr. Krabs"},
                "group_type_index": 0,
            },
        )

        hogql_response = execute_hogql_query(
            parse_select(
                """
                select properties
                from groups
                where index = {index}
                  and key = {key}
                """,
                placeholders={
                    "index": ast.Constant(value=group.group_type_index),
                    "key": ast.Constant(value=group.group_key),
                },
            ),
            self.team,
        )
        self.assertEqual(hogql_response.results, [('{"name": "Mr. Krabs"}',)])

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$delete_group_property",
            event_source="ee_ch_views_groups",
            distinct_id=str(self.team.uuid),
            timestamp=mock.ANY,
            properties={
                "$group_type": group_type_mapping.group_type,
                "$group_key": group.group_key,
                "$group_unset": ["industry"],
            },
            process_person_profile=False,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key=org:5&group_type_index=0",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.json())
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["activity"], "update_property")
        self.assertEqual(response.json()["results"][0]["scope"], "Group")
        self.assertEqual(response.json()["results"][0]["item_id"], str(group.pk))
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["type"], "Group")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["action"], "deleted")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["before"], "finance")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["after"], None)
        self._assert_group_activity_records_group_type(0)

    @time_machine.travel("2021-05-02", tick=False)
    def test_group_property_crud_delete_missing_key(self):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:5&group_type_index=0",
            {},
        )
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    def test_group_property_crud_delete_invalid_group_key(self):
        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:0&group_type_index=0",
            {"$unset": "industry"},
        )
        self.assertEqual(response.status_code, 404)

    def test_delete_property_missing_group_type_index(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:5",
            {"$unset": "industry"},
        )
        self.assertEqual(response.status_code, 400)

    def test_delete_property_missing_group_key(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_type_index=0",
            {"$unset": "industry"},
        )
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    @patch("products.groups.backend.presentation.views.capture_internal")
    def test_delete_property_nonexistent_property(self, mock_capture):
        mock_capture.return_value = mock.MagicMock(status_code=200)
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:5",
            properties={"industry": "finance"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:5&group_type_index=0",
            {"$unset": "nonexistent"},
        )
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    def test_delete_property_non_string_unset(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:5",
            properties={"industry": "finance"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/delete_property?group_key=org:5&group_type_index=0",
            {"$unset": ["industry"]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @time_machine.travel("2021-05-02", tick=False)
    @patch("products.groups.backend.presentation.views.capture_internal")
    def test_get_group_activities_success(self, mock_capture):
        # Mock the response to return a 200 OK
        mock_capture.return_value = mock.MagicMock(status_code=200)

        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        group = create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        # Triggers the entry
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
            {"key": "industry", "value": "technology"},
        )

        self.assertEqual(response.status_code, 200)

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key=org:5&group_type_index=0",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.json())
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["activity"], "update_property")
        self.assertEqual(response.json()["results"][0]["scope"], "Group")
        self.assertEqual(response.json()["results"][0]["item_id"], str(group.pk))
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["type"], "Group")
        self.assertEqual(response.json()["results"][0]["detail"]["changes"][0]["action"], "changed")

    @time_machine.travel("2021-05-02", tick=False)
    @patch("products.groups.backend.presentation.views.capture_internal")
    def test_get_group_activities_invalid_group(self, mock_capture):
        # Mock the response to return a 200 OK
        mock_capture.return_value = mock.MagicMock(status_code=200)

        group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=0,
            group_type="organization",
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=typed_group_type_index(group_type_mapping.group_type_index),
            group_key="org:5",
            properties={"industry": "finance", "name": "Mr. Krabs"},
        )

        # Triggers the entry
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:5&group_type_index=0",
            {"key": "industry", "value": "technology"},
        )

        self.assertEqual(response.status_code, 200)

        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/activity?group_key=org:5&group_type_index=1",
        )

        self.assertEqual(response.status_code, 404)

    @time_machine.travel("2021-05-10", tick=False)
    @snapshot_clickhouse_queries
    def test_related_groups(self):
        self._create_related_groups_data()

        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/related?id=0::0&group_type_index=0"
        ).json()
        self.assertEqual(
            response_data,
            [
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "last_seen_at": None,
                    "distinct_ids": ["1", "2"],
                    "id": "01795392-cc00-0003-7dc7-67a694604d72",
                    "uuid": "01795392-cc00-0003-7dc7-67a694604d72",
                    "is_identified": False,
                    "name": "1",
                    "properties": {},
                    "type": "person",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "1::2",
                    "group_type_index": 1,
                    "id": "1::2",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "1::3",
                    "group_type_index": 1,
                    "id": "1::3",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
            ],
        )

    @time_machine.travel("2021-05-10", tick=False)
    @snapshot_clickhouse_queries
    def test_related_groups_person(self):
        uuid = self._create_related_groups_data()

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups/related?id={uuid}").json()
        self.assertEqual(
            response_data,
            [
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "0::0",
                    "group_type_index": 0,
                    "id": "0::0",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "0::1",
                    "group_type_index": 0,
                    "id": "0::1",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "1::2",
                    "group_type_index": 1,
                    "id": "1::2",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
                {
                    "created_at": "2021-05-10T00:00:00Z",
                    "group_key": "1::3",
                    "group_type_index": 1,
                    "id": "1::3",
                    "properties": {},
                    "type": "group",
                    "matched_recordings": [],
                    "value_at_data_point": None,
                },
            ],
        )

    @time_machine.travel("2021-05-10", tick=False)
    def test_related_groups_person_returns_current_and_detached_historical_groups(self) -> None:
        create_group_type_mapping(team=self.team, project=self.project, group_type_index=0, group_type="company")
        person = create_person(team=self.team, distinct_ids=["current-id"])
        for distinct_id, stored_person_id, group_key in [
            ("current-id", person.uuid, "current-company"),
            ("detached-id", uuid4(), "historical-company"),
        ]:
            create_group(team_id=self.team.pk, group_type_index=0, group_key=group_key)
            _create_event(
                event="$pageview",
                team=self.team,
                distinct_id=distinct_id,
                person_id=str(stored_person_id),
                timestamp="2021-05-05 00:00:00",
                properties={"$group_0": group_key},
            )
        create_person_id_override_by_distinct_id("detached-id", "current-id", self.team.pk, version=1)

        response = self.client.get(f"/api/projects/{self.team.id}/groups/related?id={person.uuid}")

        assert response.status_code == 200
        assert {group["group_key"] for group in response.json()} == {"current-company", "historical-company"}

    def test_related_missing_id(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups/related?group_type_index=0")
        self.assertEqual(response.status_code, 400)

    def test_property_values(self):
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:5",
            properties={"industry": "finance"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:6",
            properties={"industry": "technology"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:7",
            properties={"industry": "finance-technology"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=1,
            group_key="org:1",
            properties={"industry": "finance"},
        )

        # Test without query parameter
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=0"
        ).json()["results"]
        self.assertEqual(len(response_data), 3)
        self.assertEqual(
            response_data,
            [
                {"name": "finance", "count": 1},
                {"name": "finance-technology", "count": 1},
                {"name": "technology", "count": 1},
            ],
        )

        # Test with query parameter
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=0&value=fin"
        ).json()["results"]
        self.assertEqual(len(response_data), 2)
        self.assertEqual(response_data, [{"name": "finance", "count": 1}, {"name": "finance-technology", "count": 1}])

        # Test with query parameter - case insensitive
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=0&value=TECH"
        ).json()["results"]
        self.assertEqual(len(response_data), 2)
        self.assertEqual(
            response_data, [{"name": "finance-technology", "count": 1}, {"name": "technology", "count": 1}]
        )

        # Test with query parameter - no matches
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=0&value=healthcare"
        ).json()["results"]
        self.assertEqual(len(response_data), 0)
        self.assertEqual(response_data, [])

        # Test with query parameter - exact match
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=0&value=technology"
        ).json()["results"]
        self.assertEqual(len(response_data), 2)
        self.assertEqual(
            response_data, [{"name": "finance-technology", "count": 1}, {"name": "technology", "count": 1}]
        )

        # Test with different group_type_index
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=industry&group_type_index=1&value=fin"
        ).json()["results"]
        self.assertEqual(len(response_data), 1)
        self.assertEqual(response_data, [{"name": "finance", "count": 1}])

    def test_empty_property_values(self):
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:5",
            properties={"industry": "finance"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:6",
            properties={"industry": "technology"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=1,
            group_key="org:1",
            properties={"industry": "finance"},
        )
        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups/property_values/?key=name&group_type_index=0"
        ).json()["results"]
        self.assertEqual(len(response_data), 0)
        self.assertEqual(response_data, [])

    def test_property_values_missing_group_type_index(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups/property_values/?key=name")
        self.assertEqual(response.status_code, 400)

    def test_property_values_missing_key(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups/property_values/?group_type_index=0")
        self.assertEqual(response.status_code, 400)

    def test_update_groups_metadata(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="playlist", group_type_index=1
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="another", group_type_index=2
        )

        response_data = self.client.patch(
            f"/api/projects/{self.team.id}/groups_types/update_metadata",
            [
                {"group_type_index": 0, "name_singular": "organization!"},
                {
                    "group_type_index": 1,
                    "group_type": "rename attempt",
                    "name_plural": "playlists",
                },
            ],
        ).json()

        self.assertEqual(
            response_data,
            [
                {
                    "group_type_index": 0,
                    "group_type": "organization",
                    "name_singular": "organization!",
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 1,
                    "group_type": "playlist",
                    "name_singular": None,
                    "name_plural": "playlists",
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 2,
                    "group_type": "another",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
            ],
        )

    def test_list_group_types(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="playlist", group_type_index=1
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="another", group_type_index=2
        )

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups_types").json()

        self.assertEqual(
            response_data,
            [
                {
                    "group_type_index": 0,
                    "group_type": "organization",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 1,
                    "group_type": "playlist",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 2,
                    "group_type": "another",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
            ],
        )

    def test_cannot_list_group_types_of_another_org(self):
        other_org = Organization.objects.create(name="other org")
        other_team = Team.objects.create(organization=other_org, name="other project")

        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="playlist", group_type_index=1
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="another", group_type_index=2
        )

        response = self.client.get(f"/api/projects/{other_team.id}/groups_types")  # No access to this project

        self.assertEqual(response.status_code, 403, response.json())
        self.assertEqual(
            response.json(),
            self.permission_denied_response("You don't have access to the project."),
        )

    def test_cannot_list_group_types_of_another_org_with_sharing_token(self):
        sharing_configuration = SharingConfiguration.objects.create(team=self.team, enabled=True)

        other_org = Organization.objects.create(name="other org")
        other_team = Team.objects.create(organization=other_org, name="other project")

        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="playlist", group_type_index=1
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="another", group_type_index=2
        )

        response = self.client.get(
            f"/api/projects/{other_team.id}/groups_types/?sharing_access_token={sharing_configuration.access_token}"
        )

        self.assertEqual(response.status_code, 403, response.json())
        self.assertEqual(
            response.json(),
            self.permission_denied_response("You do not have permission to perform this action."),
        )

    def test_can_list_group_types_of_another_org_with_sharing_access_token(self):
        other_org = Organization.objects.create(name="other org")
        other_team = Team.objects.create(organization=other_org, name="other project")
        sharing_configuration = SharingConfiguration.objects.create(team=other_team, enabled=True)

        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="playlist", group_type_index=1
        )
        create_group_type_mapping_without_created_at(
            team=other_team, project_id=other_team.project_id, group_type="another", group_type_index=2
        )

        disabled_response = self.client.get(
            f"/api/projects/{other_team.id}/groups_types/?sharing_access_token={sharing_configuration.access_token}"
        ).json()

        self.assertEqual(
            disabled_response,
            [
                {
                    "group_type_index": 0,
                    "group_type": "organization",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 1,
                    "group_type": "playlist",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
                {
                    "group_type_index": 2,
                    "group_type": "another",
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": None,
                    "default_columns": None,
                    "created_at": None,
                },
            ],
        )

        # Disable the config now
        sharing_configuration.enabled = False
        sharing_configuration.save()

        disabled_response = self.client.get(
            f"/api/projects/{other_team.id}/groups_types?sharing_access_token={sharing_configuration.access_token}"
        )

        self.assertEqual(disabled_response.status_code, 403, disabled_response.json())
        self.assertEqual(
            disabled_response.json(),
            self.unauthenticated_response("Sharing access token is invalid.", "authentication_failed"),
        )

    def test_create_detail_dashboard_success(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        response = self.client.put(
            f"/api/projects/{self.team.id}/groups_types/create_detail_dashboard",
            {"group_type_index": 0},
        )
        self.assertEqual(response.status_code, 200)

        group_type_mapping = get_group_type_mapping_instance(project_id=self.team.project_id, group_type_index=0)
        self.assertIsNotNone(group_type_mapping.detail_dashboard_id)

    def test_create_detail_dashboard_duplicate(self):
        group_type = create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        dashboard_id = create_group_type_detail_dashboard(
            self.team, self.user, group_type="organization", name_singular=None, name_plural=None
        )
        update_group_type_mapping_fields(group_type, fields={"detail_dashboard_id": dashboard_id}, caller_tag="test")

        response = self.client.put(
            f"/api/projects/{self.team.id}/groups_types/create_detail_dashboard",
            {"group_type_index": 0},
        )
        self.assertEqual(response.status_code, 400)

    def test_create_detail_dashboard_not_found(self):
        response = self.client.put(
            f"/api/projects/{self.team.id}/groups_types/create_detail_dashboard",
            {"group_type_index": 1},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json().get("detail"), "Group type not found")

    def test_set_default_columns_success(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        response = self.client.put(
            f"/api/projects/{self.team.id}/groups_types/set_default_columns",
            {"group_type_index": 0, "default_columns": ["$group_0", "$group_1"]},
        )
        self.assertEqual(response.status_code, 200)

        group_type_mapping = get_group_type_mapping_instance(project_id=self.team.project_id, group_type_index=0)
        self.assertEqual(group_type_mapping.default_columns, ["$group_0", "$group_1"])

    def test_set_default_columns_not_found(self):
        response = self.client.put(
            f"/api/projects/{self.team.id}/groups_types/set_default_columns",
            {"group_type_index": 1, "default_columns": ["$group_0", "$group_1"]},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json().get("detail"), "Group type not found")

    def _create_related_groups_data(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="playlist", group_type_index=1
        )

        uuid = UUID("01795392-cc00-0003-7dc7-67a694604d72")

        create_person(uuid=uuid, team=self.team, distinct_ids=["1", "2"])
        create_person(team=self.team, distinct_ids=["3"])
        create_person(team=self.team, distinct_ids=["4"])

        create_group(self.team.pk, 0, "0::0")
        create_group(self.team.pk, 0, "0::1")
        create_group(self.team.pk, 1, "1::2")
        create_group(self.team.pk, 1, "1::3")
        create_group(self.team.pk, 1, "1::4")
        create_group(self.team.pk, 1, "1::5")

        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="1",
            timestamp="2021-05-05 00:00:00",
            properties={"$group_0": "0::0", "$group_1": "1::2"},
        )

        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="1",
            timestamp="2021-05-05 00:00:00",
            properties={"$group_0": "0::0", "$group_1": "1::3"},
        )

        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="1",
            timestamp="2021-05-05 00:00:00",
            properties={"$group_0": "0::1", "$group_1": "1::3"},
        )

        # Event too old, not counted
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="1",
            timestamp="2000-05-05 00:00:00",
            properties={"$group_0": "0::0", "$group_1": "1::4"},
        )

        # No such group exists in groups table
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="1",
            timestamp="2000-05-05 00:00:00",
            properties={"$group_0": "0::0", "$group_1": "no such group"},
        )

        return uuid


class GroupsTypesViewSetTestCase(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/groups_types"

    def _set_member_project_access(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="member",
        )

    def test_write_requires_owning_team(self) -> None:
        view = GroupsTypesViewSet()
        view.request = Request(APIRequestFactory().delete("/"))
        environment = Team(id=self.team.id, project_id=0, organization=self.organization)

        with patch.object(view, "_get_team_from_request", return_value=environment):
            for _ in range(2):
                with self.assertRaises(NotFound):
                    _ = view.team

    def test_delete(self):
        group_type_data = {
            "team": self.team,
            "project": self.project,
            "group_type": "organization",
            "group_type_index": 0,
        }
        group_type = create_group_type_mapping_without_created_at(**group_type_data)
        delete_url = self.url + f"/{group_type.group_type_index}"

        delete_response = self.client.delete(delete_url)

        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        remaining_indices = [m["group_type_index"] for m in get_group_types_for_project(self.team.project_id)]
        self.assertNotIn(group_type.group_type_index, remaining_indices)

        list_response = self.client.get(self.url)

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_response.json()), 0)

    def test_delete_nonexistent(self):
        response = self.client.delete(self.url + "/99")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand([("project", False), ("child_environment", True)])
    def test_member_cannot_delete_group_type(self, _name: str, child_environment: bool) -> None:
        group_type = create_group_type_mapping(
            team=self.team, project=self.project, group_type="organization", group_type_index=0
        )
        self._set_member_project_access()
        data = {}
        if child_environment:
            child_team = Team.objects.create(
                organization=self.organization, project=self.project, parent_team=self.team
            )
            AccessControl.objects.create(
                team=child_team, resource="project", resource_id=str(child_team.id), access_level="admin"
            )
            data["token"] = child_team.api_token

        response = self.client.delete(self.url + f"/{group_type.group_type_index}", data=data, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        remaining_indices = [
            mapping["group_type_index"] for mapping in get_group_types_for_project(self.team.project_id)
        ]
        self.assertIn(group_type.group_type_index, remaining_indices)

    @parameterized.expand(
        [
            ("personal_api_key", False, status.HTTP_403_FORBIDDEN),
            ("personal_api_key", True, status.HTTP_204_NO_CONTENT),
            ("oauth", False, status.HTTP_403_FORBIDDEN),
            ("oauth", True, status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_group_type_write_credential_scope(
        self, credential_type: str, includes_project: bool, expected_status: int
    ) -> None:
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        self._set_member_project_access()
        AccessControl.objects.filter(team=self.team, resource="project").update(access_level="admin")
        child_team = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        scoped_teams = [child_team.id, self.team.id] if includes_project else [child_team.id]
        if credential_type == "personal_api_key":
            token = self.create_personal_api_key_with_scopes(["group:write"])
            PersonalAPIKey.objects.filter(user=self.user).update(scoped_teams=scoped_teams)
        else:
            application = OAuthApplication.objects.create(
                name="Test App",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
                organization=self.organization,
                user=self.user,
            )
            access_token = OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token=f"pha_group_type_scope_{uuid4().hex}",
                expires=now() + timedelta(hours=1),
                scope="group:write",
                scoped_teams=scoped_teams,
            )
            token = access_token.token
        self.client.logout()

        response = self.client.delete(
            self.url + "/0",
            data={"token": child_team.api_token},
            format="multipart",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, expected_status, response.json() if response.content else None)
        remaining_indices = [mapping["group_type_index"] for mapping in get_group_types_for_project(self.project.id)]
        self.assertEqual(0 in remaining_indices, expected_status == status.HTTP_403_FORBIDDEN)

    @parameterized.expand(
        [
            ("editor", "editor", status.HTTP_200_OK),
            ("viewer", "editor", status.HTTP_403_FORBIDDEN),
            ("editor", "viewer", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_create_detail_dashboard(self, dashboard_access: str, insight_access: str, expected_status: int) -> None:
        self._set_member_project_access()
        AccessControl.objects.filter(team=self.team, resource="project").update(access_level="admin")
        for resource, access_level in [("dashboard", dashboard_access), ("insight", insight_access)]:
            AccessControl.objects.create(team=self.team, resource=resource, access_level=access_level)
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        existing_dashboard_ids = set(dashboard_ids(team_id=self.team.id))
        insight_count = Insight.objects.filter(team=self.team).count()

        response = self.client.put(self.url + "/create_detail_dashboard", {"group_type_index": 0})

        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_403_FORBIDDEN:
            self.assertEqual(set(dashboard_ids(team_id=self.team.id)), existing_dashboard_ids)
            self.assertEqual(Insight.objects.filter(team=self.team).count(), insight_count)
            group_type = get_group_type_mapping_instance(project_id=self.project.id, group_type_index=0)
            self.assertIsNone(group_type.detail_dashboard_id)
            return
        data = response.json()
        self.assertEqual(data["group_type"], "organization")
        self.assertEqual(data["group_type_index"], 0)
        self.assertIsNotNone(data["detail_dashboard"])

    def test_member_cannot_create_detail_dashboard(self):
        self._set_member_project_access()
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)

        response = self.client.put(self.url + "/create_detail_dashboard", {"group_type_index": 0})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        group_type = get_group_type_mapping_instance(project_id=self.team.project_id, group_type_index=0)
        self.assertIsNone(group_type.detail_dashboard_id)

    def test_member_cannot_set_default_columns(self):
        self._set_member_project_access()
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)

        response = self.client.put(
            self.url + "/set_default_columns",
            {"group_type_index": 0, "default_columns": ["name"]},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        group_type = get_group_type_mapping_instance(project_id=self.team.project_id, group_type_index=0)
        self.assertIsNone(group_type.default_columns)

    def _seed_cache(self):
        """Populate both cache keys with well-formed but stale data so we can verify invalidation."""
        cache_key = f"{GROUP_TYPES_CACHE_KEY_PREFIX}{self.team.project_id}"
        stale_cache_key = f"{GROUP_TYPES_STALE_CACHE_KEY_PREFIX}{self.team.project_id}"
        stale_row = {
            "group_type": "organization",
            "group_type_index": 0,
            "name_singular": None,
            "name_plural": None,
            "detail_dashboard": None,
            "default_columns": None,
            "created_at": None,
        }
        cache.set(cache_key, [stale_row], 300)
        cache.set(stale_cache_key, [stale_row], 300)
        return cache_key, stale_cache_key

    def test_list_serves_from_group_types_cache(self):
        # No GroupTypeMapping rows exist — a response can only come from the cached helper
        cache_key = f"{GROUP_TYPES_CACHE_KEY_PREFIX}{self.team.project_id}"
        cache.set(
            cache_key,
            [
                {
                    "group_type": "organization",
                    "group_type_index": 0,
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": 7,
                    "default_columns": ["name"],
                    "created_at": None,
                }
            ],
            300,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            [
                {
                    "group_type": "organization",
                    "group_type_index": 0,
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard": 7,
                    "default_columns": ["name"],
                    "created_at": None,
                }
            ],
        )

    def test_list_normalizes_legacy_detail_dashboard_id_cache_key(self):
        # Cache entries written before the personhog converter matched the ORM
        # .values() shape carry "detail_dashboard_id" — the response must still
        # expose "detail_dashboard"
        cache_key = f"{GROUP_TYPES_CACHE_KEY_PREFIX}{self.team.project_id}"
        cache.set(
            cache_key,
            [
                {
                    "group_type": "organization",
                    "group_type_index": 0,
                    "name_singular": None,
                    "name_plural": None,
                    "detail_dashboard_id": 42,
                    "default_columns": None,
                    "created_at": None,
                }
            ],
            300,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["detail_dashboard"], 42)
        self.assertNotIn("detail_dashboard_id", response.json()[0])

    def test_update_metadata_invalidates_cache(self):
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        cache_key, stale_cache_key = self._seed_cache()

        response = self.client.patch(
            self.url + "/update_metadata",
            [{"group_type_index": 0, "name_singular": "org"}],
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # update_metadata responds with the list, which re-populates both caches with fresh rows
        self.assertEqual(cache.get(cache_key)[0]["name_singular"], "org")
        self.assertEqual(cache.get(stale_cache_key)[0]["name_singular"], "org")

    @parameterized.expand(["update_metadata", "update_metadata_for_agents"])
    def test_update_metadata_rejects_more_rows_than_group_types(self, action: str) -> None:
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        rows = [{"group_type_index": 0, "name_singular": "org"}] * (GROUP_TYPES_LIMIT + 1)
        body = rows if action == "update_metadata" else {"updates": rows}

        response = self.client.patch(f"{self.url}/{action}", body, content_type="application/json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_metadata_for_agents_accepts_object_body(self):
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)

        response = self.client.patch(
            self.url + "/update_metadata_for_agents",
            {"updates": [{"group_type_index": 0, "name_singular": "workspace", "name_plural": "workspaces"}]},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["name_singular"], "workspace")
        self.assertEqual(response.json()[0]["name_plural"], "workspaces")

    def test_destroy_invalidates_cache(self):
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        cache_key, stale_cache_key = self._seed_cache()

        response = self.client.delete(self.url + "/0")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertIsNone(cache.get(cache_key))
        self.assertIsNone(cache.get(stale_cache_key))

    def test_create_detail_dashboard_invalidates_cache(self):
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        cache_key, stale_cache_key = self._seed_cache()

        response = self.client.put(self.url + "/create_detail_dashboard", {"group_type_index": 0})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(cache.get(cache_key))
        self.assertIsNone(cache.get(stale_cache_key))

    def test_set_default_columns_invalidates_cache(self):
        create_group_type_mapping(team=self.team, project=self.project, group_type="organization", group_type_index=0)
        cache_key, stale_cache_key = self._seed_cache()

        response = self.client.put(
            self.url + "/set_default_columns",
            {"group_type_index": 0, "default_columns": ["name", "email"]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(cache.get(cache_key))
        self.assertIsNone(cache.get(stale_cache_key))

    def test_update_metadata_non_admin_cannot_modify_protected_fields(self):
        group_type = create_group_type_mapping(
            team=self.team, project=self.project, group_type="organization", group_type_index=0
        )
        self._set_member_project_access()

        response = self.client.patch(
            self.url + "/update_metadata",
            [{"group_type_index": group_type.group_type_index, "name_singular": "Org", "name_plural": "Orgs"}],
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        group_type = get_group_type_mapping_instance(
            project_id=self.team.project_id, group_type_index=group_type.group_type_index
        )
        self.assertIsNone(group_type.name_singular)
        self.assertIsNone(group_type.name_plural)

    def test_update_metadata_admin_can_modify_protected_fields(self):
        group_type = create_group_type_mapping(
            team=self.team, project=self.project, group_type="organization", group_type_index=0
        )
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        response = self.client.patch(
            self.url + "/update_metadata",
            [{"group_type_index": group_type.group_type_index, "name_singular": "Org", "name_plural": "Orgs"}],
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        group_type = get_group_type_mapping_instance(
            project_id=self.team.project_id, group_type_index=group_type.group_type_index
        )
        self.assertEqual(group_type.name_singular, "Org")
        self.assertEqual(group_type.name_plural, "Orgs")


class GroupPropertyDefinitionsTestCase(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.group_type_index: GroupTypeIndex = 0
        self.group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=self.group_type_index,
            group_type="organization",
        )
        self.group_key = "test_company"
        self.base_url = f"/api/projects/{self.team.id}/groups/"

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_create_group_creates_property_definitions(self, mock_capture):
        data = {
            "group_type_index": self.group_type_index,
            "group_key": self.group_key,
            "group_properties": {"name": "Test Company", "employees": 100, "is_active": True, "revenue": 50000.50},
        }

        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_capture.assert_called_once()

        property_definitions = {
            definition.name: definition
            for definition in find_property_definitions(
                team_id=self.team.id, type=PropertyDefinitionType.GROUP, group_type_index=self.group_type_index
            )
        }

        self.assertEqual(len(property_definitions), 4)

        name_prop = property_definitions["name"]
        self.assertEqual(name_prop.property_type, "String")
        self.assertFalse(name_prop.is_numerical)

        employees_prop = property_definitions["employees"]
        self.assertEqual(employees_prop.property_type, "Numeric")
        self.assertTrue(employees_prop.is_numerical)

        is_active_prop = property_definitions["is_active"]
        self.assertEqual(is_active_prop.property_type, "Boolean")
        self.assertFalse(is_active_prop.is_numerical)

        revenue_prop = property_definitions["revenue"]
        self.assertEqual(revenue_prop.property_type, "Numeric")
        self.assertTrue(revenue_prop.is_numerical)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_property_creates_property_definition(self, mock_capture):
        create_group(
            team_id=self.team.pk,
            group_type_index=self.group_type_index,
            group_key=self.group_key,
            properties={"existing": "value"},
        )

        data = {"key": "new_property", "value": "test_value"}
        response = self.client.post(
            f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
            data,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_capture.assert_called_once()

        [prop_def] = find_property_definitions(
            team_id=self.team.id,
            name="new_property",
            type=PropertyDefinitionType.GROUP,
            group_type_index=self.group_type_index,
        )
        self.assertEqual(prop_def.property_type, "String")
        self.assertFalse(prop_def.is_numerical)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_property_with_different_types(self, mock_capture):
        create_group(
            team_id=self.team.pk, group_type_index=self.group_type_index, group_key=self.group_key, properties={}
        )

        test_cases = [
            ("string_prop", "test", "String", False),
            ("number_prop", 42, "Numeric", True),
            ("float_prop", 3.14, "Numeric", True),
            ("bool_prop", True, "Boolean", False),
            ("bool_string_true", "true", "Boolean", False),
            ("bool_string_false", "false", "Boolean", False),
        ]
        for prop_name, prop_value, expected_type, expected_numerical in test_cases:
            with self.subTest(prop_name):
                mock_capture.reset_mock()
                data = {"key": prop_name, "value": prop_value}
                response = self.client.post(
                    f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
                    data,
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                mock_capture.assert_called_once()

                [prop_def] = find_property_definitions(
                    team_id=self.team.id,
                    name=prop_name,
                    type=PropertyDefinitionType.GROUP,
                    group_type_index=self.group_type_index,
                )

                self.assertEqual(prop_def.property_type, expected_type)
                self.assertEqual(prop_def.is_numerical, expected_numerical)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_existing_property_definition(self, mock_capture):
        create_group(
            team_id=self.team.pk, group_type_index=self.group_type_index, group_key=self.group_key, properties={}
        )

        string_prop_data = {"key": "test_prop", "value": "string_value"}
        self.client.post(
            f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
            string_prop_data,
            format="json",
        )

        numerical_prop_data = {"key": "test_prop", "value": 123}
        self.client.post(
            f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
            numerical_prop_data,
            format="json",
        )

        [prop_def] = find_property_definitions(
            team_id=self.team.id,
            name="test_prop",
            type=PropertyDefinitionType.GROUP,
            group_type_index=self.group_type_index,
        )
        self.assertEqual(prop_def.property_type, "Numeric")
        self.assertTrue(prop_def.is_numerical)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_property_missing_key(self, mock_capture):
        mock_capture.return_value = mock.MagicMock(status_code=200)
        create_group(
            team_id=self.team.pk, group_type_index=self.group_type_index, group_key=self.group_key, properties={}
        )

        response = self.client.post(
            f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
            {"value": "something"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_property_empty_key(self, mock_capture):
        mock_capture.return_value = mock.MagicMock(status_code=200)
        create_group(
            team_id=self.team.pk, group_type_index=self.group_type_index, group_key=self.group_key, properties={}
        )

        response = self.client.post(
            f"{self.base_url}update_property?group_key={self.group_key}&group_type_index={self.group_type_index}",
            {"key": "", "value": "something"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_property_definitions_have_correct_group_type_index(self, mock_capture):
        self.group_type_mapping = create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type_index=1,
            group_type="team",
        )
        data = {"group_type_index": 1, "group_key": "test_key", "group_properties": {"test_prop": "value"}}

        response = self.client.post(self.base_url, data, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_capture.assert_called_once()
        [prop_def] = find_property_definitions(
            team_id=self.team.id, name="test_prop", type=PropertyDefinitionType.GROUP, group_type_index=1
        )
        self.assertEqual(prop_def.group_type_index, 1)


class TestListGroupsFunction(ClickhouseTestMixin, APIBaseTest):
    @time_machine.travel("2021-05-03", tick=False)
    def test_returns_groups_ordered_by_created_at_desc(self):
        with time_machine.travel("2021-05-01", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={})
        with time_machine.travel("2021-05-02", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:2", properties={})

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 2
        assert result.groups[0].group_key == "org:2"
        assert result.groups[1].group_key == "org:1"
        assert result.has_more is False

    @time_machine.travel("2021-05-04", tick=False)
    def test_pagination_with_limit(self):
        with time_machine.travel("2021-05-01", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={})
        with time_machine.travel("2021-05-02", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:2", properties={})
        with time_machine.travel("2021-05-03", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:3", properties={})

        result = list_groups(team_id=self.team.pk, group_type_index=0, limit=2)

        assert len(result.groups) == 2
        assert result.groups[0].group_key == "org:3"
        assert result.groups[1].group_key == "org:2"
        assert result.has_more is True

    @time_machine.travel("2021-05-03", tick=False)
    def test_has_more_at_default_limit(self):
        for i in range(101):
            raw_create_group_ch(
                team_id=self.team.pk, group_type_index=0, group_key=f"org:{i:03d}", properties={}, created_at=now()
            )

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 100
        assert result.has_more is True

    @time_machine.travel("2021-05-06", tick=False)
    def test_pagination_cursor_returns_next_page(self):
        for day in range(1, 6):
            with time_machine.travel(f"2021-05-0{day}", tick=False):
                create_group(
                    team_id=self.team.pk,
                    group_type_index=0,
                    group_key=f"org:{day}",
                    properties={"plan": "pro" if day % 2 else "free"},
                )

        page1 = list_groups(team_id=self.team.pk, group_type_index=0, limit=2)
        assert [g.group_key for g in page1.groups] == ["org:5", "org:4"]
        last = page1.groups[-1]

        page2 = list_groups(
            team_id=self.team.pk,
            group_type_index=0,
            cursor_created_at_us=int(last.created_at.timestamp() * 1_000_000),
            cursor_group_key=last.group_key,
            limit=2,
        )

        assert [g.group_key for g in page2.groups] == ["org:3", "org:2"]
        assert page2.has_more is True

        first = page1.groups[0]
        with self.capture_select_queries() as queries:
            searched = list_groups(
                team_id=self.team.pk,
                group_type_index=0,
                search="pro",
                cursor_created_at_us=int(first.created_at.timestamp() * 1_000_000),
                cursor_group_key=first.group_key,
                limit=1,
            )

        assert [g.group_key for g in searched.groups] == ["org:3"]
        assert searched.has_more is True
        # Results alone cannot show that both queries stop at limit + 1 keys and that only the
        # property-reading query aggregates whole properties.
        sql = next(query for query in queries if "globalIn(tuple(" in query)
        assert sql.count("LIMIT 2") == 2
        assert sql.count("argMax(groups.group_properties,") == 1

    @time_machine.travel("2021-05-04", tick=False)
    def test_pagination_cursor_breaks_created_at_ties_on_group_key(self):
        # Four groups created at the same instant: keyset pagination must fall back to the
        # group_key tiebreaker (descending) and neither skip nor duplicate a row across pages.
        # The tie spans more than limit + 1 keys, so the key-selection query's own tiebreak decides
        # which keys reach a page.
        with time_machine.travel("2021-05-01", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:a", properties={})
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:b", properties={})
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:c", properties={})
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:d", properties={})

        page1 = list_groups(team_id=self.team.pk, group_type_index=0, limit=2)
        assert [g.group_key for g in page1.groups] == ["org:d", "org:c"]
        assert page1.has_more is True

        last = page1.groups[-1]
        page2 = list_groups(
            team_id=self.team.pk,
            group_type_index=0,
            cursor_created_at_us=int(last.created_at.timestamp() * 1_000_000),
            cursor_group_key=last.group_key,
            limit=2,
        )
        assert [g.group_key for g in page2.groups] == ["org:b", "org:a"]
        assert page2.has_more is False

    @time_machine.travel("2021-05-03", tick=False)
    def test_search_escapes_like_wildcards(self):
        # A literal "%" in the search term must match literally, not act as a wildcard.
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={"name": "50% off"})
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:2", properties={"name": "discount"})

        matched = list_groups(team_id=self.team.pk, group_type_index=0, search="50%")
        assert [g.group_key for g in matched.groups] == ["org:1"]

        # A bare "%" would match every group if treated as a wildcard; escaped, it matches only the
        # group whose properties contain a literal "%" (org:1's "50% off"), proving the escape works.
        literal = list_groups(team_id=self.team.pk, group_type_index=0, search="%")
        assert [g.group_key for g in literal.groups] == ["org:1"]

    @time_machine.travel("2021-05-03", tick=False)
    def test_search_filters_by_properties(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={"name": "Acme Corp"})
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:2", properties={"name": "Beta Inc"})

        result = list_groups(team_id=self.team.pk, group_type_index=0, search="Acme")

        assert len(result.groups) == 1
        assert result.groups[0].group_key == "org:1"

    @time_machine.travel("2021-05-03", tick=False)
    def test_search_matches_group_key_exact(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:alpha", properties={"name": "Alpha"})
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:beta", properties={"name": "Beta"})

        result = list_groups(team_id=self.team.pk, group_type_index=0, search="org:alpha")

        assert len(result.groups) == 1
        assert result.groups[0].group_key == "org:alpha"

    @time_machine.travel("2021-05-03", tick=False)
    def test_group_key_contains_filter(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:alpha", properties={})
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:beta", properties={})

        result = list_groups(team_id=self.team.pk, group_type_index=0, group_key_contains="alpha")

        assert len(result.groups) == 1
        assert result.groups[0].group_key == "org:alpha"

    @time_machine.travel("2021-05-03", tick=False)
    def test_filters_by_group_type_index(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={"name": "Org"})
        # The same key under another type is a different group; its versions must not merge in.
        create_group(team_id=self.team.pk, group_type_index=1, group_key="org:1", properties={"name": "Company"})

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert [(g.group_key, g.group_properties) for g in result.groups] == [("org:1", {"name": "Org"})]

    @time_machine.travel("2021-05-03", tick=False)
    def test_empty_result(self):
        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 0
        assert result.has_more is False

    @time_machine.travel("2021-05-03", tick=False)
    def test_scopes_results_to_team(self):
        # An identically-keyed group under a different team must never surface — the query is
        # team-scoped by HogQL, so this guards against a cross-team leak.
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={})
        raw_create_group_ch(
            team_id=self.team.pk + 100000,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "OTHER TEAM"},
            created_at=now(),
        )

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 1
        assert result.groups[0].group_key == "org:1"
        assert result.groups[0].group_properties == {}

    def test_returns_latest_properties_after_update(self):
        with time_machine.travel("2021-05-01", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={"name": "Old"})
        with time_machine.travel("2021-05-02", tick=False):
            raw_create_group_ch(
                team_id=self.team.pk,
                group_type_index=0,
                group_key="org:1",
                properties={"name": "New"},
                created_at=now(),
            )

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 1
        assert result.groups[0].group_properties == {"name": "New"}
        assert list_groups(team_id=self.team.pk, group_type_index=0, search="Old").groups == []
        searched = list_groups(team_id=self.team.pk, group_type_index=0, search="New")
        assert [(g.group_key, g.group_properties) for g in searched.groups] == [("org:1", {"name": "New"})]

    @time_machine.travel("2021-05-03", tick=False)
    def test_preserves_complex_property_values(self):
        # Properties survive the ClickHouse string -> json.loads -> dict round-trip with types intact.
        props = {"count": 5, "active": True, "ratio": 1.5, "tags": ["a", "b"], "nested": {"x": 1}, "missing": None}
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties=props)

        result = list_groups(team_id=self.team.pk, group_type_index=0)

        assert len(result.groups) == 1
        assert result.groups[0].group_properties == props

    @time_machine.travel("2021-05-03", tick=False)
    def test_search_is_case_insensitive(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:alpha", properties={"name": "Acme Corp"})

        # Properties substring with a lowercased term, and key-exact with an uppercased term.
        by_props = list_groups(team_id=self.team.pk, group_type_index=0, search="acme")
        by_key = list_groups(team_id=self.team.pk, group_type_index=0, search="ORG:ALPHA")

        assert [g.group_key for g in by_props.groups] == ["org:alpha"]
        assert [g.group_key for g in by_key.groups] == ["org:alpha"]

    @time_machine.travel("2021-05-03", tick=False)
    def test_search_no_match_returns_empty(self):
        create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={"name": "Acme"})

        result = list_groups(team_id=self.team.pk, group_type_index=0, search="zzz-no-such-thing")

        assert result.groups == []
        assert result.has_more is False

    @time_machine.travel("2021-05-04", tick=False)
    def test_has_more_false_when_result_count_equals_limit(self):
        with time_machine.travel("2021-05-01", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:1", properties={})
        with time_machine.travel("2021-05-02", tick=False):
            create_group(team_id=self.team.pk, group_type_index=0, group_key="org:2", properties={})

        result = list_groups(team_id=self.team.pk, group_type_index=0, limit=2)

        assert len(result.groups) == 2
        assert result.has_more is False


class TestGroupsListAPIContract(ClickhouseTestMixin, APIBaseTest):
    @time_machine.travel("2021-05-02", tick=False)
    def test_response_format_matches_contract(self):
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "Test"},
        )

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0").json()

        assert "next" in response_data
        assert "previous" in response_data
        assert "results" in response_data
        assert response_data["next"] is None
        assert response_data["previous"] is None
        assert len(response_data["results"]) == 1
        result = response_data["results"][0]
        assert result["group_key"] == "org:1"
        assert result["group_type_index"] == 0
        assert result["group_properties"] == {"name": "Test"}
        assert "created_at" in result

    @time_machine.travel("2021-05-02", tick=False)
    def test_invalid_group_type_index_returns_400(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=abc")
        assert response.status_code == 400

    @time_machine.travel("2021-05-02", tick=False)
    def test_cursor_pagination_via_api(self):
        for i in range(3):
            with time_machine.travel(f"2021-05-0{i + 1}", tick=False):
                create_group(
                    team_id=self.team.pk,
                    group_type_index=0,
                    group_key=f"org:{i}",
                    properties={},
                )

        page1 = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0").json()

        assert page1["next"] is None
        assert len(page1["results"]) == 3
        assert page1["results"][0]["group_key"] == "org:2"
        assert page1["results"][-1]["group_key"] == "org:0"

    @time_machine.travel("2021-05-02", tick=False)
    def test_cursor_roundtrip(self):
        cursor = _encode_groups_cursor(1620000000000_000, "org:42")
        created_at_us, group_key = _decode_groups_cursor(cursor)

        assert created_at_us == 1620000000000_000
        assert group_key == "org:42"

    @time_machine.travel("2021-05-02", tick=False)
    def test_cursor_backward_compat_ms(self):
        cursor = _encode_groups_cursor(1620000000000, "org:42")
        created_at_us, group_key = _decode_groups_cursor(cursor)

        assert created_at_us == 1620000000000_000
        assert group_key == "org:42"

    @time_machine.travel("2021-05-02", tick=False)
    def test_old_format_cursor_is_treated_as_no_cursor(self):
        # Pre-deploy cursors encoded the tiebreaker as "i" (PG id) with no "k". The new keyset can't
        # honor that boundary, so the decoder degrades it to no cursor (restart from the first page).
        old_cursor = base64.urlsafe_b64encode(json.dumps({"c": 1620000000000_000, "i": 42}).encode()).decode()

        created_at_us, group_key = _decode_groups_cursor(old_cursor)

        assert created_at_us == 0
        assert group_key == ""

    @time_machine.travel("2021-05-02", tick=False)
    def test_invalid_cursor_is_ignored(self):
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={},
        )

        response_data = self.client.get(
            f"/api/projects/{self.team.id}/groups?group_type_index=0&cursor=invalid_cursor"
        ).json()

        assert len(response_data["results"]) == 1

    @time_machine.travel("2021-05-02", tick=False)
    def test_find_uses_personhog_routed_lookup(self):
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "Test"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index=0&group_key=org:1")

        assert response.status_code == 200
        data = response.json()
        assert data["group_key"] == "org:1"
        assert data["group_properties"] == {"name": "Test"}

    @time_machine.travel("2021-05-02", tick=False)
    def test_find_nonexistent_returns_404(self):
        response = self.client.get(f"/api/projects/{self.team.id}/groups/find?group_type_index=0&group_key=nonexistent")
        assert response.status_code == 404

    @time_machine.travel("2021-05-02", tick=False)
    @patch("products.groups.backend.presentation.views.list_groups")
    def test_list_api_has_more_produces_next_url(self, mock_list_groups):
        # The viewset turns a has_more result into a forward cursor in the `next` URL.
        groups = [
            Group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                group_properties={},
                created_at=now(),
            )
            for i in range(100)
        ]
        mock_list_groups.return_value = ListGroupsResult(groups=groups, has_more=True)

        response_data = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0").json()

        assert response_data["next"] is not None
        assert "cursor=" in response_data["next"]
        assert "group_type_index=0" in response_data["next"]
        assert len(response_data["results"]) == 100


class TestGroupsRestrictedProperties(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.restricted_def = PropertyDefinition.objects.create(
            team=self.team,
            name="arr",
            property_type="Numeric",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=0,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.restricted_def,
            access_level=PropertyAccessLevel.NONE.value,
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "Acme", "arr": 1000},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=1,
            group_key="company:1",
            properties={"name": "Other", "arr": 5},
        )

    def _list_properties(self, group_type_index: int) -> dict[str, Any]:
        response = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index={group_type_index}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        return results[0]["group_properties"]

    def _find_properties(self, group_type_index: int, group_key: str) -> dict[str, Any]:
        response = self.client.get(
            f"/api/projects/{self.team.id}/groups/find?group_type_index={group_type_index}"
            f"&group_key={group_key}&skip_create_notebook=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()["group_properties"]

    def test_list_hides_restricted_group_property(self) -> None:
        self.assertEqual(self._list_properties(0), {"name": "Acme"})

    def test_find_hides_restricted_group_property(self) -> None:
        self.assertEqual(self._find_properties(0, "org:1"), {"name": "Acme"})

    def test_restriction_is_scoped_to_its_group_type(self) -> None:
        self.assertEqual(self._list_properties(1), {"name": "Other", "arr": 5})
        self.assertEqual(self._find_properties(1, "company:1"), {"name": "Other", "arr": 5})

    def test_allowed_user_still_sees_restricted_group_property(self) -> None:
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.restricted_def,
            access_level=PropertyAccessLevel.READ.value,
            organization_member=self.organization_membership,
        )
        self.assertEqual(self._list_properties(0), {"name": "Acme", "arr": 1000})
        self.assertEqual(self._find_properties(0, "org:1"), {"name": "Acme", "arr": 1000})

    def test_properties_visible_without_property_access_control_feature(self) -> None:
        self.organization.available_product_features = []
        self.organization.save()
        self.assertEqual(self._list_properties(0), {"name": "Acme", "arr": 1000})
        self.assertEqual(self._find_properties(0, "org:1"), {"name": "Acme", "arr": 1000})

    def _grant_member_access(self, access_level: PropertyAccessLevel) -> None:
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.restricted_def,
            access_level=access_level.value,
            organization_member=self.organization_membership,
        )

    @parameterized.expand([("restricted", None, 0), ("allowed", PropertyAccessLevel.READ, 1)])
    def test_property_values_respects_restrictions(
        self, _name: str, member_level: PropertyAccessLevel | None, expected_count: int
    ) -> None:
        if member_level is not None:
            self._grant_member_access(member_level)
        response = self.client.get(f"/api/projects/{self.team.id}/groups/property_values/?key=arr&group_type_index=0")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), expected_count)

    @parameterized.expand(
        [
            (f"{operation}_{level_name}", operation, member_level, expected_status)
            for operation, allowed_status in [
                ("update_property", status.HTTP_200_OK),
                ("delete_property", status.HTTP_200_OK),
                ("create", status.HTTP_201_CREATED),
            ]
            for level_name, member_level, expected_status in [
                ("default_none", None, status.HTTP_400_BAD_REQUEST),
                ("read", PropertyAccessLevel.READ, status.HTTP_400_BAD_REQUEST),
                ("read_write", PropertyAccessLevel.READ_WRITE, allowed_status),
            ]
        ]
    )
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_writes_require_write_access(
        self,
        _name: str,
        operation: str,
        member_level: PropertyAccessLevel | None,
        expected_status: int,
        _mock_capture: mock.MagicMock,
    ) -> None:
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type_index=0, group_type="organization"
        )
        if member_level is not None:
            self._grant_member_access(member_level)

        base_url = f"/api/projects/{self.team.id}/groups"
        if operation == "update_property":
            response = self.client.post(
                f"{base_url}/update_property?group_key=org:1&group_type_index=0", {"key": "arr", "value": 2000}
            )
        elif operation == "delete_property":
            response = self.client.post(
                f"{base_url}/delete_property?group_key=org:1&group_type_index=0", {"$unset": "arr"}
            )
        else:
            response = self.client.post(
                base_url,
                {"group_key": "org:2", "group_type_index": 0, "group_properties": {"arr": 1}},
                format="json",
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertEqual(
                response.json()["detail"], "You do not have write access to the following properties: arr."
            )

    @parameterized.expand(
        [
            ("restricted_value", None, "1000", 0),
            ("unrestricted_value", None, "Acme", 1),
            ("allowed_user", PropertyAccessLevel.READ, "1000", 1),
        ]
    )
    def test_list_search_ignores_restricted_properties(
        self, _name: str, member_level: PropertyAccessLevel | None, search: str, expected_count: int
    ) -> None:
        if member_level is not None:
            self._grant_member_access(member_level)
        response = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0&search={search}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), expected_count)

    def _restrict_nested_customer_tax_id(self) -> PropertyDefinition:
        nested_def = PropertyDefinition.objects.create(
            team=self.team,
            name="customer.tax_id",
            property_type="String",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=0,
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=nested_def, access_level=PropertyAccessLevel.NONE.value
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:2",
            properties={"name": "Initech", "customer": {"tier": "gold", "tax_id": "example-tax-id"}},
        )
        return nested_def

    @parameterized.expand(
        [
            ("sibling_of_restricted_path", None, "gold", ["org:2"]),
            ("parent_of_restricted_path", None, "customer", ["org:2"]),
            ("restricted_nested_value", None, "example-tax-id", []),
            ("restricted_nested_key", None, "tax_id", []),
            ("allowed_user_nested_value", PropertyAccessLevel.READ, "example-tax-id", ["org:2"]),
        ]
    )
    def test_list_search_skips_only_restricted_nested_values(
        self, _name: str, member_level: PropertyAccessLevel | None, search: str, expected_keys: list[str]
    ) -> None:
        nested_def = self._restrict_nested_customer_tax_id()
        if member_level is not None:
            PropertyAccessControl.objects.create(
                team=self.team,
                property_definition=nested_def,
                access_level=member_level.value,
                organization_member=self.organization_membership,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/groups?group_type_index=0&search={search}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([group["group_key"] for group in response.json()["results"]], expected_keys)

    def test_list_search_reads_masked_properties(self) -> None:
        self._restrict_nested_customer_tax_id()
        restricted_properties = access_control_api.get_restricted_properties_for_group_type(
            user=self.user, team_id=self.team.pk, group_type_index=0
        )

        printed: dict[str, Any] = {}

        def print_query(query: ast.SelectQuery, *, context: HogQLContext, **_kwargs: Any) -> mock.MagicMock:
            print_context = HogQLContext(
                team_id=self.team.pk,
                team=self.team,
                enable_select_queries=True,
                restricted_properties=context.restricted_properties,
            )
            printed["sql"], _ = prepare_and_print_ast(query, context=print_context, dialect="clickhouse")
            printed["values"] = print_context.values
            return mock.MagicMock(results=[])

        with patch("posthog.hogql.query.execute_hogql_query", side_effect=print_query):
            list_groups(
                team_id=self.team.pk, group_type_index=0, search="gold", restricted_properties=restricted_properties
            )

        # The search reads the properties blob through the mask, so it never sees a restricted value.
        having = printed["sql"].split("HAVING", 1)[1]
        self.assertIn("ilike(toString(if(empty(", having)
        self.assertIn("JSONDropKeysPool(", having)
        self.assertIn(["arr", "customer.tax_id"], list(printed["values"].values()))

    def test_related_hides_restricted_properties(self) -> None:
        for index, group_type in [(0, "organization"), (1, "company")]:
            create_group_type_mapping_without_created_at(
                team=self.team, project_id=self.team.project_id, group_type_index=index, group_type=group_type
            )
        email_def = PropertyDefinition.objects.create(team=self.team, name="email", type=PropertyDefinition.Type.PERSON)
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=email_def, access_level=PropertyAccessLevel.NONE.value
        )
        create_person(team=self.team, distinct_ids=["p1"], properties={"email": "a@example.com", "plan": "pro"})
        _create_event(
            event="$pageview",
            team=self.team,
            distinct_id="p1",
            timestamp=now(),
            properties={"$group_0": "org:1", "$group_1": "company:1"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/groups/related?id=company:1&group_type_index=1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        properties_by_type = {actor["type"]: actor["properties"] for actor in response.json()}
        self.assertEqual(properties_by_type, {"person": {"plan": "pro"}, "group": {"name": "Acme"}})
        person_actor = next(actor for actor in response.json() if actor["type"] == "person")
        self.assertEqual(person_actor["name"], "p1")

    def _restrict_nested_group_property(self, customer: Any = None) -> None:
        nested_def = PropertyDefinition.objects.create(
            team=self.team, name="customer.tax_id", type=PropertyDefinition.Type.GROUP, group_type_index=0
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=nested_def, access_level=PropertyAccessLevel.NONE.value
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:2",
            properties={
                "customer": customer if customer is not None else {"tax_id": "T-1", "tier": "gold"},
                "customer.tax_id": "T-1",
                "plan": "pro",
            },
        )

    @parameterized.expand(
        [
            ("object", {"tax_id": "T-1", "tier": "gold"}, {"tier": "gold"}),
            ("array", [{"tax_id": "T-1", "tier": "gold"}, "x"], [{"tier": "gold"}, "x"]),
        ]
    )
    def test_find_hides_restricted_nested_group_property(self, _name: str, customer: Any, expected: Any) -> None:
        self._restrict_nested_group_property(customer)
        self.assertEqual(self._find_properties(0, "org:2"), {"customer": expected, "plan": "pro"})

    @parameterized.expand([("parent", "customer"), ("child", "customer.tax_id")])
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_update_property_blocks_keys_overlapping_nested_restriction(
        self, _name: str, key: str, _mock_capture: mock.MagicMock
    ) -> None:
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type_index=0, group_type="organization"
        )
        self._restrict_nested_group_property()
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:2&group_type_index=0",
            {"key": key, "value": "x"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())

    @parameterized.expand([("integer", 123), ("empty", "")])
    def test_update_property_rejects_non_string_key(self, _name: str, key: Any) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:1&group_type_index=0",
            {"key": key, "value": "x"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._find_properties(0, "org:1"), {"name": "Acme"})

    @parameterized.expand([("restricted", None, None), ("allowed", PropertyAccessLevel.READ, 2000)])
    @mock.patch("products.groups.backend.presentation.views.capture_internal")
    def test_activity_hides_restricted_property_values(
        self,
        _name: str,
        member_level: PropertyAccessLevel | None,
        expected_after: int | None,
        _mock_capture: mock.MagicMock,
    ) -> None:
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type_index=0, group_type="organization"
        )
        write_grant = PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=self.restricted_def,
            access_level=PropertyAccessLevel.READ_WRITE.value,
            organization_member=self.organization_membership,
        )
        update_response = self.client.post(
            f"/api/projects/{self.team.id}/groups/update_property?group_key=org:1&group_type_index=0",
            {"key": "arr", "value": 2000},
            format="json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)
        write_grant.delete()
        if member_level is not None:
            self._grant_member_access(member_level)

        response = self.client.get(f"/api/projects/{self.team.id}/groups/activity?group_key=org:1&group_type_index=0")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        changes = [
            change
            for entry in response.json()["results"]
            if entry["detail"]["name"] == "arr"
            for change in entry["detail"]["changes"]
        ]
        self.assertEqual([change["after"] for change in changes], [expected_after])


class TestGroupTypeMetadataUpdateRequestSerializer(SimpleTestCase):
    @parameterized.expand([("at_limit", GROUP_TYPES_LIMIT, True), ("over_limit", GROUP_TYPES_LIMIT + 1, False)])
    def test_caps_updates_at_group_types_limit(self, _name: str, count: int, expected_valid: bool) -> None:
        serializer = GroupTypeMetadataUpdateRequestSerializer(
            data={"updates": [{"group_type_index": 0, "name_singular": "org"}] * count}
        )
        assert serializer.is_valid() is expected_valid
        if not expected_valid:
            assert serializer.errors["updates"][0].code == "max_length"
