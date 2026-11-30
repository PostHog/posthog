from datetime import UTC, datetime, timedelta
from typing import Any, Optional, cast
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import dateutil.parser
from parameterized import parameterized
from rest_framework import status

from posthog.api.event_definition import BULK_HIDE_FLAG, BulkHideBurstRateThrottle, BulkHideSustainedRateThrottle
from posthog.api.test.test_event_definition import EventFixture, capture_event
from posthog.api.test.test_organization import create_organization
from posthog.api.test.test_team import create_team
from posthog.api.test.test_user import create_user
from posthog.models import ActivityLog, ObjectMediaPreview, Tag, Team, UploadedMedia, User
from posthog.models.event_filter_config import EventFilterConfig, EventFilterMode
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.rate_limit import PersonalApiKeyOrUserRateThrottle

from products.access_control.backend.models.access_control import AccessControl
from products.event_definitions.backend.logic.definition_metadata import copy_definition_metadata
from products.event_definitions.backend.models import EventDefinitionMetadata
from products.event_definitions.backend.models.event_definition import EventDefinition
from products.exports.backend.models.exported_asset import ExportedAsset

from ee.models.event_definition import EnterpriseEventDefinition
from ee.models.license import License, LicenseManager


@time_machine.travel("2020-01-02", tick=False)
class TestEventDefinitionEnterpriseAPI(APIBaseTest):
    demo_team: Team = None  # type: ignore
    user: User = None  # type: ignore

    """
    Ignoring the verified field we'd expect ordering purchase, watched_movie, entered_free_trial, $pageview
    With it we expect watched_movie, entered_free_trial, purchase, $pageview
    """
    EXPECTED_EVENT_DEFINITIONS: list[dict[str, Any]] = [
        {"name": "purchase", "verified": None},
        {"name": "entered_free_trial", "verified": True},
        {"name": "watched_movie", "verified": True},
        {"name": "$pageview", "verified": None},
    ]

    @classmethod
    def setUpTestData(cls):
        cls.organization = create_organization(name="test org")
        cls.demo_team = create_team(organization=cls.organization)
        cls.user = create_user("user", "pass", cls.organization)

        # The list reads the metadata copy, which a save of an ee row writes only once the save commits
        with cls.captureOnCommitCallbacks(execute=True):
            for event_definition in cls.EXPECTED_EVENT_DEFINITIONS:
                EnterpriseEventDefinition.objects.create(name=event_definition["name"], team_id=cls.demo_team.pk)
                capture_event(
                    event=EventFixture(
                        event=event_definition["name"],
                        team_id=cls.demo_team.pk,
                        distinct_id="abc",
                        timestamp=datetime(2020, 1, 1),
                        properties={},
                    )
                )

    def test_list_event_definitions(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        response = self.client.get("/api/projects/@current/event_definitions/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], len(self.EXPECTED_EVENT_DEFINITIONS))

        self.assertEqual(
            [(r["name"], r["verified"]) for r in response.json()["results"]],
            [
                ("$pageview", False),
                ("entered_free_trial", False),
                ("purchase", False),
                ("watched_movie", False),
            ],
        )

        with self.captureOnCommitCallbacks(execute=True):
            for event_definition in self.EXPECTED_EVENT_DEFINITIONS:
                definition = EnterpriseEventDefinition.objects.filter(
                    name=event_definition["name"], team=self.demo_team
                ).first()
                if definition is None:
                    raise AssertionError(f"Event definition {event_definition['name']} not found")
                definition.verified = event_definition["verified"] or False
                definition.save()

        response = self.client.get("/api/projects/@current/event_definitions/")

        assert [(r["name"], r["verified"]) for r in response.json()["results"]] == [
            ("$pageview", False),
            ("entered_free_trial", True),
            ("purchase", False),
            ("watched_movie", True),
        ]

    def test_list_reads_each_enterprise_field_from_the_metadata_table(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        metadata_user = create_user("metadata_user", "pass", self.organization)
        with self.captureOnCommitCallbacks(execute=True):
            event = EnterpriseEventDefinition.objects.create(
                team=self.demo_team,
                name="signup_completed",
                description="enterprise description",
                owner=self.user,
                updated_by=self.user,
                verified=True,
                verified_at=timezone.now(),
                verified_by=self.user,
                default_columns=["enterprise_column"],
            )
        EventDefinitionMetadata.all_teams.filter(pk=event.pk).update(
            description="metadata description",
            owner=metadata_user,
            updated_at=datetime(2019, 12, 1, tzinfo=UTC),
            updated_by=metadata_user,
            verified=False,
            verified_at=None,
            verified_by=None,
            hidden=True,
            default_columns=["metadata_column"],
        )

        response = self.client.get("/api/projects/@current/event_definitions/?names=signup_completed")

        assert response.status_code == status.HTTP_200_OK
        [row] = response.json()["results"]
        assert {
            "description": row["description"],
            "owner": row["owner"]["id"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"]["id"],
            "verified": row["verified"],
            "verified_at": row["verified_at"],
            "verified_by": row["verified_by"],
            "hidden": row["hidden"],
            "default_columns": row["default_columns"],
        } == {
            "description": "metadata description",
            "owner": metadata_user.id,
            "updated_at": "2019-12-01T00:00:00Z",
            "updated_by": metadata_user.id,
            "verified": False,
            "verified_at": None,
            "verified_by": None,
            "hidden": True,
            "default_columns": ["metadata_column"],
        }

    def test_retrieve_existing_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        tag = Tag.objects.create(name="deprecated", team_id=self.demo_team.id)
        event.tagged_items.create(tag_id=tag.id)
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data["name"], "enterprise event")
        self.assertEqual(response_data["description"], "")
        self.assertEqual(response_data["tags"], ["deprecated"])
        self.assertEqual(response_data["owner"]["id"], self.user.id)

        self.assertAlmostEqual(
            (timezone.now() - dateutil.parser.isoparse(response_data["created_at"])).total_seconds(),
            0,
            delta=1,
        )
        self.assertIn("last_seen_at", response_data)

    def test_retrieve_create_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EventDefinition.objects.create(team=self.demo_team, name="event")
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        enterprise_event = EnterpriseEventDefinition.objects.filter(id=event.id).first()
        event.refresh_from_db()
        self.assertEqual(enterprise_event.eventdefinition_ptr_id, event.id)  # type: ignore
        self.assertEqual(enterprise_event.name, event.name)  # type: ignore
        self.assertEqual(enterprise_event.team.id, event.team.id)  # type: ignore

    def test_search_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        with self.captureOnCommitCallbacks(execute=True):
            enterprise_property = EnterpriseEventDefinition.objects.create(
                team=self.demo_team, name="enterprise event", owner=self.user
            )
            regular_event = EnterpriseEventDefinition.objects.create(
                team=self.demo_team, name="regular event", owner=self.user
            )
        tag = Tag.objects.create(name="deprecated", team_id=self.demo_team.id)
        enterprise_property.tagged_items.create(tag_id=tag.id)
        regular_event.tagged_items.create(tag_id=tag.id)

        response = self.client.get(f"/api/projects/@current/event_definitions/?search=enter")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(
            sorted([r["name"] for r in response_data["results"]]),
            ["entered_free_trial", "enterprise event"],
        )

        enterprise_event = next((r for r in response_data["results"] if r["name"] == "enterprise event"), None)
        assert enterprise_event is not None
        assert enterprise_event["description"] == ""
        assert enterprise_event["tags"] == ["deprecated"]
        assert enterprise_event["owner"]["id"] == self.user.id

        response = self.client.get(f"/api/projects/@current/event_definitions/?search=enterprise")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(len(response_data["results"]), 1)

        response = self.client.get(f"/api/projects/@current/event_definitions/?search=e ev")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(
            sorted([r["name"] for r in response_data["results"]]),
            ["$pageview", "enterprise event", "regular event"],
        )

        response = self.client.get(f"/api/projects/@current/event_definitions/?search=bust")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(len(response_data["results"]), 0)

    @parameterized.expand(
        [
            # $pageview is a core PostHog event, so it's treated as verified
            ("verified_only", "true", ["$pageview", "entered_free_trial", "watched_movie"]),
            ("unverified_only", "false", ["purchase"]),
            ("all_when_not_specified", None, ["$pageview", "entered_free_trial", "purchase", "watched_movie"]),
        ]
    )
    def test_filter_event_definitions_by_verified(
        self, _name: str, verified_param: Optional[str], expected_names: list[str]
    ):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        for event_definition in self.EXPECTED_EVENT_DEFINITIONS:
            EventDefinitionMetadata.all_teams.filter(
                event_definition__name=event_definition["name"], team=self.demo_team
            ).update(verified=event_definition["verified"] or False)

        url = "/api/projects/@current/event_definitions/"
        if verified_param is not None:
            url += f"?verified={verified_param}"

        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert sorted([r["name"] for r in response.json()["results"]]) == expected_names

    def test_update_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2038, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{str(event.id)}/",
            {"description": "This is a description.", "tags": ["official", "internal"]},
        )
        response_data = response.json()
        self.assertEqual(response_data["description"], "This is a description.")
        self.assertEqual(response_data["updated_by"]["first_name"], self.user.first_name)
        self.assertEqual(set(response_data["tags"]), {"official", "internal"})

        event.refresh_from_db()
        self.assertEqual(event.description, "This is a description.")
        self.assertEqual(
            set(event.tagged_items.values_list("tag__name", flat=True)),
            {"official", "internal"},
        )

        activity_log: Optional[ActivityLog] = ActivityLog.objects.filter(scope="EventDefinition").first()
        assert activity_log is not None
        assert activity_log.detail is not None
        self.assertEqual(activity_log.scope, "EventDefinition")
        self.assertEqual(activity_log.activity, "changed")
        self.assertEqual(activity_log.detail["name"], "enterprise event")
        self.assertEqual(activity_log.user, self.user)
        assert sorted(activity_log.detail["changes"], key=lambda x: x["field"]) == [
            {
                "action": "changed",
                "after": "This is a description.",
                "before": "",
                "field": "description",
                "type": "EventDefinition",
            },
            {
                "action": "changed",
                "after": ["official", "internal"],
                "before": [],
                "field": "tags",
                "type": "EventDefinition",
            },
        ]

    def test_can_get_event_verification_data(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None
        assert response.json()["updated_at"] == "2020-01-02T00:00:00Z"

        query_list_response = self.client.get(f"/api/projects/@current/event_definitions")
        matches = [p["name"] for p in query_list_response.json()["results"] if p["name"] == "enterprise event"]
        assert len(matches) == 1

    def test_verify_then_unverify(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None

        # Verify the event
        self.client.patch(f"/api/projects/@current/event_definitions/{event.id}", {"verified": True})
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is True
        assert response.json()["verified_by"]["id"] == self.user.id
        assert response.json()["verified_at"] == "2020-01-02T00:00:00Z"

        # Unverify the event
        self.client.patch(f"/api/projects/@current/event_definitions/{event.id}", {"verified": False})
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None

    @parameterized.expand([("verify", True), ("unverify", False)])
    def test_bulk_update_verified_flips_state_and_skips_noops(self, _name, target):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        already = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="bulk_verify_already", verified=target
        )
        to_change = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="bulk_verify_change", verified=not target
        )

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(already.id), str(to_change.id)], "verified": target},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        # Only the event that actually changed is reported; the one already in the target state is skipped.
        assert {u["id"] for u in data["updated"]} == {str(to_change.id)}
        assert all(u["verified"] is target for u in data["updated"])
        assert data["skipped"] == []

        already.refresh_from_db()
        to_change.refresh_from_db()
        assert already.verified is target
        assert to_change.verified is target
        assert to_change.updated_by_id == self.user.id
        # Verifying stamps metadata; unverifying clears it.
        if target:
            assert to_change.verified_by_id == self.user.id
            assert to_change.verified_at is not None
        else:
            assert to_change.verified_by_id is None
            assert to_change.verified_at is None

    def test_bulk_update_verified_promotes_base_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        # A base row with no enterprise extension, as created during ingestion.
        base = EventDefinition.objects.create(team=self.demo_team, name="ingested_only_event")
        assert not EnterpriseEventDefinition.objects.filter(id=base.id).exists()

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(base.id)], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["updated"] == [{"id": str(base.id), "verified": True}]
        promoted = EnterpriseEventDefinition.objects.get(id=base.id)
        assert promoted.verified is True
        assert promoted.verified_by_id == self.user.id

    def test_bulk_update_verified_logs_activity_per_event(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        events = [
            EnterpriseEventDefinition.objects.create(team=self.demo_team, name=f"bulk_log_event_{i}", verified=False)
            for i in range(3)
        ]
        ActivityLog.objects.filter(team_id=self.demo_team.pk, scope="EventDefinition").delete()

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(e.id) for e in events], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["updated"]) == 3

        logs = ActivityLog.objects.filter(team_id=self.demo_team.pk, scope="EventDefinition", activity="changed")
        assert logs.count() == 3
        assert {log.item_id for log in logs} == {str(e.id) for e in events}
        for log in logs:
            assert log.user == self.user
            assert log.detail is not None
            verified_changes = [c for c in (log.detail.get("changes") or []) if c["field"] == "verified"]
            assert verified_changes == [
                {"type": "EventDefinition", "action": "changed", "field": "verified", "before": False, "after": True}
            ]

    def test_bulk_update_verified_copies_the_metadata_in_one_statement(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        events = [
            EnterpriseEventDefinition.objects.create(team=self.demo_team, name=f"bulk_copy_{i}") for i in range(3)
        ]

        with (
            patch(
                "products.event_definitions.backend.logic.definition_metadata.copy_definition_metadata",
                wraps=copy_definition_metadata,
            ) as copy,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
                {"ids": [str(e.id) for e in events], "verified": True},
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        copy.assert_called_once()
        metadata = EventDefinitionMetadata.objects.for_team(self.demo_team.pk, canonical=True)
        assert set(metadata.filter(verified=True).values_list("pk", flat=True)) == {e.id for e in events}

    def test_bulk_update_verified_ignores_event_definitions_in_other_project(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        mine = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_verify_mine", verified=False)
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        other = EnterpriseEventDefinition.objects.create(team=other_team, name="bulk_verify_other", verified=False)

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(mine.id), str(other.id)], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert {u["id"] for u in data["updated"]} == {str(mine.id)}
        assert data["skipped"] == [{"id": str(other.id), "reason": "Not found"}]

        mine.refresh_from_db()
        other.refresh_from_db()
        assert mine.verified is True
        assert other.verified is False

    def test_bulk_update_verified_unhides_event_when_verifying(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        hidden_event = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="bulk_verify_hidden", verified=False, hidden=True
        )

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(hidden_event.id)], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK
        hidden_event.refresh_from_db()
        assert hidden_event.verified is True
        assert hidden_event.hidden is False

    def test_bulk_update_verified_deduplicates_repeated_ids(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_verify_dupe", verified=False)
        ActivityLog.objects.filter(team_id=self.demo_team.pk, scope="EventDefinition").delete()

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(event.id), str(event.id)], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        # A repeated id is applied and reported once, not once per occurrence.
        assert response.json()["updated"] == [{"id": str(event.id), "verified": True}]
        assert (
            ActivityLog.objects.filter(team_id=self.demo_team.pk, scope="EventDefinition", activity="changed").count()
            == 1
        )

    @patch("posthog.api.event_definition.log_activity")
    def test_bulk_update_verified_rolls_back_batch_on_error(self, mock_log_activity):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        first = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="bulk_verify_atomic_1", verified=False
        )
        second = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="bulk_verify_atomic_2", verified=False
        )
        # Fail once the second event is mid-flight, after the first has already been written.
        mock_log_activity.side_effect = [None, RuntimeError("boom")]

        # The unhandled error surfaces as a 500 rather than propagating: PostHog's DRF exception
        # handler catches it before the test client can re-raise.
        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
            {"ids": [str(first.id), str(second.id)], "verified": True},
        )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

        first.refresh_from_db()
        second.refresh_from_db()
        # The batch is atomic: a failure on the second event rolls back the first too.
        assert first.verified is False
        assert second.verified is False

    @parameterized.expand(
        [
            # Ingestion creates base rows without the enterprise extension, so hiding has to promote one.
            ("hide_base_row", True, {}, [("hidden", False, True)]),
            (
                "hide_verified",
                True,
                {"hidden": False, "verified": True},
                [("hidden", False, True), ("verified", True, False)],
            ),
            (
                "unhide_scheduled_for_deletion",
                False,
                {"hidden": True, "scheduled_deletion_at": datetime(2500, 1, 1, tzinfo=UTC)},
                [("hidden", True, False), ("scheduled_deletion_at", "2500-01-01T00:00:00+00:00", None)],
            ),
        ]
    )
    @patch("posthog.api.event_definition.posthoganalytics.feature_enabled", new=Mock(return_value=True))
    def test_bulk_update_hidden_flips_state_and_skips_noops(self, _name, target, enterprise_fields, expected_changes):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        already = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_hide_already", hidden=target)
        if enterprise_fields:
            to_change: EventDefinition = EnterpriseEventDefinition.objects.create(
                team=self.demo_team, name="bulk_hide_change", **enterprise_fields
            )
        else:
            to_change = EventDefinition.objects.create(team=self.demo_team, name="bulk_hide_change")
        ActivityLog.objects.filter(team_id=self.demo_team.pk, scope="EventDefinition").delete()

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_hidden/",
            {"ids": [str(already.id), str(to_change.id)], "hidden": target},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data["updated"] == [{"id": str(to_change.id), "hidden": target}]
        assert data["skipped"] == []

        changed = EnterpriseEventDefinition.objects.get(pk=to_change.pk)
        assert changed.hidden is target
        # An event cannot be both hidden and verified, and a scheduled delete only applies to hidden events.
        assert changed.verified is False
        assert changed.scheduled_deletion_at is None
        assert changed.updated_by_id == self.user.id

        log = ActivityLog.objects.get(team_id=self.demo_team.pk, scope="EventDefinition")
        assert (log.item_id, log.activity) == (str(to_change.id), "changed")
        assert log.detail is not None
        assert sorted((c["field"], c["before"], c["after"]) for c in log.detail["changes"]) == expected_changes

    @patch("posthog.api.event_definition.posthoganalytics.feature_enabled", new=Mock(return_value=True))
    def test_bulk_update_hidden_query_count_does_not_grow_with_the_batch(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        def hide(count: int) -> tuple[int, list[EnterpriseEventDefinition]]:
            events = [
                EnterpriseEventDefinition.objects.create(
                    team=self.demo_team, name=f"bulk_hide_batch_{count}_{i}", verified=True
                )
                for i in range(count)
            ]
            with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_hidden/",
                    {"ids": [str(e.id) for e in events], "hidden": True},
                )
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert len(response.json()["updated"]) == count
            return len(queries), events

        hide(1)  # the first request warms per-process caches
        small_count, _ = hide(2)
        large_count, events = hide(6)

        assert large_count == small_count
        # bulk_update skips save(), so the metadata copy and the activity log must still cover every row
        metadata = EventDefinitionMetadata.objects.for_team(self.demo_team.pk, canonical=True)
        assert set(metadata.filter(hidden=True, verified=False).values_list("pk", flat=True)) >= {e.id for e in events}
        assert ActivityLog.objects.filter(
            team_id=self.demo_team.pk, scope="EventDefinition", item_id__in=[str(e.id) for e in events]
        ).count() == len(events)

    @parameterized.expand([(BulkHideBurstRateThrottle,), (BulkHideSustainedRateThrottle,)])
    @patch("posthog.api.event_definition.posthoganalytics.feature_enabled", new=Mock(return_value=True))
    def test_bulk_update_hidden_throttles_session_callers(self, throttle_class: type[BulkHideBurstRateThrottle]):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_hide_throttled")
        url = f"/api/projects/{self.demo_team.pk}/event_definitions/"

        with (
            patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True),
            patch.object(PersonalApiKeyOrUserRateThrottle, "cache", LocMemCache(f"bulk-hide-{uuid4()}", {})),
            patch.object(throttle_class, "rate", "1/minute"),
        ):
            first = self.client.post(f"{url}bulk_update_hidden/", {"ids": [str(event.id)], "hidden": True})
            second = self.client.post(f"{url}bulk_update_hidden/", {"ids": [str(event.id)], "hidden": False})
            listed = self.client.get(url)

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert listed.status_code == status.HTTP_200_OK

    @patch("posthog.api.event_definition.posthoganalytics.feature_enabled", new=Mock(return_value=True))
    def test_bulk_update_hidden_ignores_event_definitions_in_other_project(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        other_team = Team.objects.create(organization=self.organization, name="other")
        other = EnterpriseEventDefinition.objects.create(team=other_team, name="bulk_hide_other", hidden=False)

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_hidden/",
            {"ids": [str(other.id)], "hidden": True},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["updated"] == []
        assert response.json()["skipped"] == [{"id": str(other.id), "reason": "Not found"}]
        other.refresh_from_db()
        assert other.hidden is False

    @parameterized.expand(
        [("flag_off", False, status.HTTP_403_FORBIDDEN, False), ("flag_on", True, status.HTTP_200_OK, True)]
    )
    def test_bulk_update_hidden_requires_the_feature_flag(self, _name, flag_on, expected_status, expected_hidden):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_hide_flagged", hidden=False)

        with patch(
            "posthog.api.event_definition.posthoganalytics.feature_enabled",
            side_effect=lambda key, *args, **kwargs: flag_on and key == BULK_HIDE_FLAG,
        ):
            response = self.client.post(
                f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_hidden/",
                {"ids": [str(event.id)], "hidden": True},
            )

        assert response.status_code == expected_status, response.json()
        if not flag_on:
            assert "Bulk hide isn't turned on" in response.json()["detail"]
        event.refresh_from_db()
        assert event.hidden is expected_hidden

    def test_bulk_update_hidden_requires_enterprise_build(self):
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_hide_foss", hidden=False)

        with patch("posthog.api.event_definition.EE_AVAILABLE", False):
            response = self.client.post(
                f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_hidden/",
                {"ids": [str(event.id)], "hidden": True},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        event.refresh_from_db()
        assert event.hidden is False

    def test_bulk_update_verified_requires_enterprise_build(self):
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="bulk_verify_foss", verified=False)

        # Without the gate, the FOSS build would 500 on the ee import instead of rejecting cleanly.
        with patch("posthog.api.event_definition.EE_AVAILABLE", False):
            response = self.client.post(
                f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
                {"ids": [str(event.id)], "verified": True},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        event.refresh_from_db()
        assert event.verified is False

    def test_bulk_update_verified_survives_concurrent_promotion(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        base = EventDefinition.objects.create(team=self.demo_team, name="bulk_verify_race")
        # The competing request's promotion of the same base row, mirroring _get_event_definition.
        competing = EnterpriseEventDefinition(eventdefinition_ptr_id=base.id, description="")
        competing.__dict__.update(base.__dict__)
        competing.save()

        real_filter = EnterpriseEventDefinition.objects.filter

        def hide_from_existence_check(*args, **kwargs):
            # Only the promotion path's existence check filters on a single id. Hiding the row
            # there recreates the interleaving where the competing promotion lands between the
            # check and the save, so the save hits the real unique constraint.
            if "id" in kwargs:
                return EnterpriseEventDefinition.objects.none()
            return real_filter(*args, **kwargs)

        with patch.object(EnterpriseEventDefinition.objects, "filter", side_effect=hide_from_existence_check):
            response = self.client.post(
                f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_verified/",
                {"ids": [str(base.id)], "verified": True},
            )

        # Losing the promotion race must fall back to the competitor's row, not fail the request.
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["updated"] == [{"id": str(base.id), "verified": True}]
        promoted = EnterpriseEventDefinition.objects.get(id=base.id)
        assert promoted.verified is True
        assert promoted.verified_by_id == self.user.id

    def test_verify_then_verify_again_no_change(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert self.user.team is not None
        assert self.user.team.pk == self.demo_team.pk

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None

        patch_result = self.client.patch(f"/api/projects/@current/event_definitions/{event.id}", {"verified": True})
        self.assertEqual(patch_result.status_code, status.HTTP_200_OK, patch_result.json())

        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        assert response.json()["verified"] is True
        assert response.json()["verified_by"]["id"] == self.user.id
        assert response.json()["verified_at"] == "2020-01-02T00:00:00Z"
        assert response.json()["updated_at"] == "2020-01-02T00:00:00Z"

        with time_machine.travel("2020-01-02T00:01:00Z", tick=False):
            self.client.patch(
                f"/api/projects/@current/event_definitions/{event.id}",
                {"verified": True},
            )
            response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is True
        assert response.json()["verified_by"]["id"] == self.user.id
        assert response.json()["verified_at"] == "2020-01-02T00:00:00Z"  # Note `verified_at` did not change
        # updated_at automatically updates on every patch request
        assert response.json()["updated_at"] == "2020-01-02T00:01:00Z"

    def test_cannot_update_verified_meta_properties_directly(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event", owner=self.user)
        response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None

        with time_machine.travel("2020-01-02T00:01:00Z", tick=False):
            self.client.patch(
                f"/api/projects/@current/event_definitions/{event.id}",
                {
                    "verified_by": self.user.id,
                    "verified_at": timezone.now(),
                },  # These properties are ignored by the serializer
            )
            response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        assert response.json()["verified"] is False
        assert response.json()["verified_by"] is None
        assert response.json()["verified_at"] is None

    def test_event_definition_no_duplicate_tags(self):
        from ee.models.license import License, LicenseManager

        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            key="key_123",
            plan="enterprise",
            valid_until=datetime(2038, 1, 19, 3, 14, 7),
        )
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="enterprise event")
        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{str(event.id)}",
            data={"tags": ["a", "b", "a"]},
        )

        self.assertListEqual(sorted(response.json()["tags"]), ["a", "b"])

    def test_exclude_hidden_events(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        with self.captureOnCommitCallbacks(execute=True):
            for name in ("visible_event", "hidden_event1", "hidden_event2"):
                EnterpriseEventDefinition.objects.create(team=self.demo_team, project=self.demo_team.project, name=name)
        EventDefinitionMetadata.all_teams.filter(
            team=self.demo_team, event_definition__name__in=["hidden_event1", "hidden_event2"]
        ).update(hidden=True)

        response = self.client.get(f"/api/projects/{self.demo_team.pk}/event_definitions/?exclude_hidden=true")
        assert response.status_code == status.HTTP_200_OK
        event_names = {p["name"] for p in response.json()["results"]}
        assert "visible_event" in event_names
        assert "hidden_event1" not in event_names
        assert "hidden_event2" not in event_names

        # Test with exclude_hidden=false (should be same as not setting it)
        response = self.client.get(f"/api/projects/{self.demo_team.pk}/event_definitions/?exclude_hidden=false")
        assert response.status_code == status.HTTP_200_OK
        event_names = {p["name"] for p in response.json()["results"]}
        assert "visible_event" in event_names
        assert "hidden_event1" in event_names
        assert "hidden_event2" in event_names

    def test_event_type_event(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        EnterpriseEventDefinition.objects.create(team=self.demo_team, name="rated_app")
        EnterpriseEventDefinition.objects.create(team=self.demo_team, name="installed_app")

        response = self.client.get("/api/projects/@current/event_definitions/?search=app&event_type=event")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2
        assert [row["name"] for row in response.json()["results"]] == ["rated_app", "installed_app"]

    def test_create_event_definition_with_description(self):
        """Test creating an event definition with enterprise fields"""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {
                "name": "conversion_event",
                "description": "User completed a conversion action",
                "owner": self.user.id,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["name"] == "conversion_event"
        assert response.json()["description"] == "User completed a conversion action"
        assert response.json()["owner"]["id"] == self.user.id
        assert response.json()["created_at"] is None
        assert response.json()["last_seen_at"] is None

        # Verify it's an EnterpriseEventDefinition in the database
        event_def = EnterpriseEventDefinition.objects.get(name="conversion_event", team=self.demo_team)
        assert event_def.description == "User completed a conversion action"
        assert event_def.owner == self.user
        assert event_def.created_at is None
        assert event_def.last_seen_at is None

        # Verify activity log was created
        activity_log = ActivityLog.objects.filter(
            scope="EventDefinition", activity="created", item_id=str(event_def.id)
        ).first()
        assert activity_log is not None

    def test_create_event_definition_with_verified(self):
        """Test creating a verified event definition"""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {
                "name": "verified_event",
                "description": "This event is verified",
                "verified": True,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["verified"] is True
        assert response.json()["verified_by"]["id"] == self.user.id
        assert response.json()["verified_at"] is not None
        assert response.json()["hidden"] is False

        # Verify in database
        event_def = EnterpriseEventDefinition.objects.get(name="verified_event", team=self.demo_team)
        assert event_def.verified is True
        assert event_def.verified_by == self.user
        assert event_def.verified_at is not None

    def test_clear_owner(self):
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="owned_event", owner=self.user)

        response = self.client.patch(f"/api/projects/@current/event_definitions/{event.id}/", {"owner": None})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["owner"] is None
        event.refresh_from_db()
        assert event.owner is None

    def test_list_filters_stay_unambiguous_when_both_tables_have_the_columns(self):
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))
        with self.captureOnCommitCallbacks(execute=True):
            EnterpriseEventDefinition.objects.create(team=self.demo_team, name="checkout_completed", verified=True)
        with connection.cursor() as cursor:
            # Run the deferred FK checks of the inserts above, or Postgres refuses the ALTER TABLE.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(
                "ALTER TABLE posthog_eventdefinition ADD COLUMN IF NOT EXISTS description text,"
                " ADD COLUMN IF NOT EXISTS verified boolean, ADD COLUMN IF NOT EXISTS hidden boolean"
            )

        response = self.client.get(
            "/api/projects/@current/event_definitions/?verified=true&exclude_hidden=true&search=checkout_completed"
        )

        assert response.status_code == status.HTTP_200_OK
        assert [row["name"] for row in response.json()["results"]] == ["checkout_completed"]

    def test_cannot_assign_owner_from_another_organization(self):
        """Owner must belong to the current organization (PATCH)."""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        other_org = create_organization(name="other org")
        other_user = create_user("other-user-patch@example.com", "pass", other_org)

        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="owner_patch_event", owner=self.user)

        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{event.id}/",
            {"owner": other_user.id},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert other_user.email.encode() not in response.content

        event.refresh_from_db()
        assert event.owner_id == self.user.id

    def test_cannot_create_with_owner_from_another_organization(self):
        """Owner must belong to the current organization (POST)."""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        other_org = create_organization(name="other org")
        other_user = create_user("other-user-post@example.com", "pass", other_org)

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {"name": "owner_post_event", "owner": other_user.id},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert other_user.email.encode() not in response.content
        assert not EnterpriseEventDefinition.objects.filter(name="owner_post_event", team=self.demo_team).exists()

    def test_can_assign_owner_from_same_organization(self):
        """Assigning an owner who is in the same org should still work."""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        same_org_user = create_user("same-org@example.com", "pass", self.organization)

        event = EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="same_org_owner_event", owner=self.user
        )

        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{event.id}/",
            {"owner": same_org_user.id},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["owner"]["id"] == same_org_user.id

        event.refresh_from_db()
        assert event.owner_id == same_org_user.id

    def test_create_event_definition_with_hidden(self):
        """Test creating a hidden event definition"""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {
                "name": "hidden_event",
                "description": "This event is hidden",
                "hidden": True,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["hidden"] is True
        assert response.json()["verified"] is False

        # Verify in database
        event_def = EnterpriseEventDefinition.objects.get(name="hidden_event", team=self.demo_team)
        assert event_def.hidden is True
        assert event_def.verified is False

    def test_create_event_definition_cannot_be_both_hidden_and_verified(self):
        """Test that an event cannot be both hidden and verified"""
        License.objects.create(key="test_key", plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7))

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {
                "name": "conflicted_event",
                "verified": True,
                "hidden": True,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_by_name_returns_enterprise_event_definition(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        EnterpriseEventDefinition.objects.create(
            team=self.demo_team, name="by_name_event", owner=self.user, description="test desc"
        )

        response = self.client.get("/api/projects/@current/event_definitions/by_name/?name=by_name_event")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "by_name_event"
        assert response.json()["description"] == "test desc"
        assert response.json()["owner"]["id"] == self.user.id

    def test_by_name_not_found(self):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        response = self.client.get("/api/projects/@current/event_definitions/by_name/?name=nonexistent")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_list_media_preview_urls_no_n_plus_one(self):
        """List endpoint batch-fetches media preview URLs instead of querying per event."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        # Create 5 events with media previews
        for i in range(5):
            event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name=f"media_event_{i}")
            media = UploadedMedia.objects.create(
                team=self.demo_team, file_name=f"screenshot_{i}.png", content_type="image/png"
            )
            ObjectMediaPreview.objects.create(team=self.demo_team, event_definition=event, uploaded_media=media)

        with CaptureQueriesContext(connection) as ctx_baseline:
            response = self.client.get("/api/projects/@current/event_definitions/")
            assert response.status_code == status.HTTP_200_OK

        baseline_queries = len(ctx_baseline)

        # Add 10 more events with media previews
        for i in range(10):
            event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name=f"extra_media_event_{i}")
            media = UploadedMedia.objects.create(
                team=self.demo_team, file_name=f"extra_{i}.png", content_type="image/png"
            )
            ObjectMediaPreview.objects.create(team=self.demo_team, event_definition=event, uploaded_media=media)

        with CaptureQueriesContext(connection) as ctx_more:
            response = self.client.get("/api/projects/@current/event_definitions/")
            assert response.status_code == status.HTTP_200_OK

        more_queries = len(ctx_more)

        # If N+1 exists, adding 10 events would add ~10 queries.
        # With batch fetching, query count should stay roughly constant.
        assert more_queries <= baseline_queries + 3, (
            f"Possible N+1: {baseline_queries} queries with 5 media events, {more_queries} queries with 15 media events"
        )

    def test_list_includes_media_preview_urls(self):
        """List endpoint returns media_preview_urls for each event definition."""
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="event_with_media")
        media = UploadedMedia.objects.create(team=self.demo_team, file_name="screenshot.png", content_type="image/png")
        ObjectMediaPreview.objects.create(team=self.demo_team, event_definition=event, uploaded_media=media)

        response = self.client.get("/api/projects/@current/event_definitions/")
        assert response.status_code == status.HTTP_200_OK

        event_data = next(r for r in response.json()["results"] if r["name"] == "event_with_media")
        assert len(event_data["media_preview_urls"]) == 1
        assert "uploaded_media" in event_data["media_preview_urls"][0]

    @parameterized.expand(
        [
            ("other_members_export", None, False),
            ("event_screenshot", "session-1", True),
        ]
    )
    def test_media_preview_urls_follow_export_access(self, _name, session_recording_id, expects_url):
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )
        other_user = User.objects.create_and_join(self.organization, "other@example.com", "password")
        event = EnterpriseEventDefinition.objects.create(team=self.demo_team, name="event_with_export")
        asset = ExportedAsset.objects.create(
            team=self.demo_team,
            export_format="image/png",
            created_by=None if session_recording_id else other_user,
            export_context={"session_recording_id": session_recording_id} if session_recording_id else None,
        )
        ObjectMediaPreview.objects.create(team=self.demo_team, event_definition=event, exported_asset=asset)

        list_response = self.client.get("/api/projects/@current/event_definitions/")
        retrieve_response = self.client.get(f"/api/projects/@current/event_definitions/{event.id}")

        listed = next(r for r in list_response.json()["results"] if r["name"] == "event_with_export")
        for urls in (listed["media_preview_urls"], retrieve_response.json()["media_preview_urls"]):
            assert len(urls) == (1 if expects_url else 0)

    def test_list_media_preview_urls_empty_when_no_media(self):
        """Events without media previews return empty media_preview_urls."""
        super(LicenseManager, cast(LicenseManager, License.objects)).create(
            plan="enterprise", valid_until=datetime(2500, 1, 19, 3, 14, 7)
        )

        response = self.client.get("/api/projects/@current/event_definitions/")
        assert response.status_code == status.HTTP_200_OK

        for result in response.json()["results"]:
            assert result["media_preview_urls"] == []


@time_machine.travel("2020-01-02", tick=False)
class TestEventDefinitionStopIngestingAPI(APIBaseTest):
    def _stop_ingesting(self, event: EventDefinition, **kwargs: Any):
        return self.client.post(
            f"/api/projects/{self.team.project_id}/event_definitions/{event.id}/stop_ingesting/", **kwargs
        )

    def test_adds_a_live_drop_condition_and_hides_the_event(self):
        event = EnterpriseEventDefinition.objects.create(
            team=self.team, name="spam_event", verified=True, verified_by=self.user, verified_at=timezone.now()
        )

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["hidden"] is True
        assert response.json()["verified"] is False

        config = EventFilterConfig.objects.get(team=self.team)
        assert config.mode == EventFilterMode.LIVE
        assert config.filter_tree == {
            "type": "or",
            "children": [{"type": "condition", "field": "event_name", "operator": "exact", "value": "spam_event"}],
        }

        event.refresh_from_db()
        assert event.hidden is True
        assert event.verified is False
        assert event.verified_by is None
        assert event.verified_at is None
        assert event.ingestion_stopped_at == timezone.now()
        assert event.scheduled_deletion_at == timezone.now() + timedelta(hours=2)
        assert response.json()["scheduled_deletion_at"] == "2020-01-02T02:00:00Z"

        log = ActivityLog.objects.get(team_id=self.team.pk, scope="EventDefinition", item_id=str(event.id))
        assert log.activity == "stopped_ingesting"
        assert log.user == self.user
        assert log.detail is not None
        assert {(c["field"], c["before"], c["after"]) for c in log.detail["changes"]} == {
            ("hidden", False, True),
            ("verified", True, False),
        }

    def test_promotes_an_ingested_event_definition(self):
        event = EventDefinition.objects.create(team=self.team, name="ingested_event")

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert EnterpriseEventDefinition.objects.get(id=event.id).hidden is True

    def test_drops_the_event_in_every_environment_of_the_project(self):
        other_team = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert set(EventFilterConfig.objects.filter(mode=EventFilterMode.LIVE).values_list("team_id", flat=True)) == {
            self.team.id,
            other_team.id,
        }

    def test_changes_nothing_when_the_event_filter_is_in_dry_run(self):
        tree = {
            "type": "or",
            "children": [{"type": "condition", "field": "distinct_id", "operator": "exact", "value": "bot"}],
        }
        EventFilterConfig.objects.create(team=self.team, mode=EventFilterMode.DRY_RUN, filter_tree=tree)
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            "The event filter is in dry run. Make it live or remove its conditions, then try again."
        )
        config = EventFilterConfig.objects.get(team=self.team)
        assert (config.mode, config.filter_tree) == (EventFilterMode.DRY_RUN, tree)
        event.refresh_from_db()
        assert event.hidden is False
        assert event.scheduled_deletion_at is None

    def test_refuses_posthog_events(self):
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="$pageview")

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not EventFilterConfig.objects.exists()

    def test_requires_enterprise_build(self):
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")

        with patch("posthog.api.event_definition.EE_AVAILABLE", False):
            response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not EventFilterConfig.objects.exists()

    @parameterized.expand(
        [
            ("event definition scope only", ["event_definition:write"], status.HTTP_403_FORBIDDEN),
            ("both scopes", ["event_definition:write", "event_filter:write"], status.HTTP_200_OK),
        ]
    )
    def test_personal_api_key_needs_the_event_filter_scope(self, _name: str, scopes: list[str], expected: int):
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="Test", user=self.user, secure_value=hash_key_value(token), scopes=scopes)
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")
        self.client.logout()

        response = self._stop_ingesting(event, HTTP_AUTHORIZATION=f"Bearer {token}")

        assert response.status_code == expected, response.json()

    def test_personal_api_key_must_reach_every_environment(self):
        Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=["event_definition:write", "event_filter:write"],
            scoped_teams=[self.team.id],
        )
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")
        self.client.logout()

        response = self._stop_ingesting(event, HTTP_AUTHORIZATION=f"Bearer {token}")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not EventFilterConfig.objects.exists()
        event.refresh_from_db()
        assert event.hidden is False

    def test_user_needs_event_filter_editor_access_in_every_environment(self):
        self.organization.available_product_features = [
            {"key": "access_control", "name": "access_control"},
            {"key": "role_based_access", "name": "role_based_access"},
        ]
        self.organization.save()
        other_team = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        AccessControl.objects.create(team=other_team, resource="event_filter", access_level="viewer")
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")

        response = self._stop_ingesting(event)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not EventFilterConfig.objects.exists()
        event.refresh_from_db()
        assert event.hidden is False

    def test_unhiding_cancels_the_scheduled_delete(self):
        event = EnterpriseEventDefinition.objects.create(
            team=self.team, name="spam_event", hidden=True, scheduled_deletion_at=timezone.now()
        )

        response = self.client.patch(
            f"/api/projects/{self.team.project_id}/event_definitions/{event.id}/", {"hidden": False}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        event.refresh_from_db()
        assert event.scheduled_deletion_at is None

    def test_bulk_verifying_cancels_the_scheduled_delete(self):
        event = EnterpriseEventDefinition.objects.create(
            team=self.team, name="spam_event", hidden=True, scheduled_deletion_at=timezone.now()
        )

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/event_definitions/bulk_update_verified/",
            {"ids": [str(event.id)], "verified": True},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        event.refresh_from_db()
        assert (event.hidden, event.scheduled_deletion_at) == (False, None)

    def test_delete_does_not_change_the_event_filter(self):
        event = EnterpriseEventDefinition.objects.create(team=self.team, name="spam_event")

        response = self.client.delete(f"/api/projects/{self.team.project_id}/event_definitions/{event.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not EventFilterConfig.objects.exists()
