from typing import Any

from posthog.test.base import APIBaseTest, _create_person, flush_persons_and_events
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized
from rest_framework import status

from posthog.api.capture import CaptureInternalResult
from posthog.api.integration_push_tokens import MAX_SUBSCRIPTIONS_PER_REQUEST, _TokenCipher, encode_device_binding
from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value


def _capture_dropping(dropped_distinct_ids: set[str], warning_details: dict[str, str] | None = None):
    captured: list[dict[str, Any]] = []

    def capture(*, events: list[dict[str, Any]], **kwargs: Any) -> CaptureInternalResult:
        captured.append({"events": events, **kwargs})
        result = CaptureInternalResult(status_code=200)
        for event in events:
            if details := (warning_details or {}).get(event["distinct_id"]):
                result.warnings.append(event["event_uuid"])
                result.results[event["event_uuid"]] = {"result": "warning", "details": details}
                continue
            lane = result.dropped if event["distinct_id"] in dropped_distinct_ids else result.ok
            lane.append(event["event_uuid"])
        return result

    return capture, captured


class TestPushTokenImport(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.apns = Integration.objects.create(
            team=self.team,
            kind="apns",
            integration_id="TEAM.com.example.app",
            config={"bundle_id": "com.example.app", "team_id": "TEAM", "key_id": "KEY"},
        )
        self.firebase = Integration.objects.create(
            team=self.team,
            kind="firebase",
            integration_id="example-project",
            config={"project_id": "example-project"},
        )

    def _import(self, integration_id: int, subscriptions: list[dict[str, str]], **options: Any):
        return self.client.post(
            f"/api/environments/{self.team.pk}/integrations/{integration_id}/push_tokens/",
            {"subscriptions": subscriptions, **options},
            format="json",
        )

    @parameterized.expand([("apns", "com.example.app"), ("firebase", "example-project")])
    def test_stores_each_device_encrypted_under_the_key_the_sender_reads(self, kind: str, app_id: str) -> None:
        for distinct_id in ["user-1", "user-2", "user-3", "user-4"]:
            _create_person(team=self.team, distinct_ids=[distinct_id])
        flush_persons_and_events()
        capture, captured = _capture_dropping(
            {"user-2"}, {"user-3": "person_processing_disabled", "user-4": "some_other_warning"}
        )
        with patch("posthog.api.integration_push_tokens.capture_batch_internal", side_effect=capture):
            response = self._import(
                getattr(self, kind).id,
                [
                    {"distinct_id": "user-1", "device_token": "a1b2c3d4"},
                    {"distinct_id": "user-1", "device_token": "a1b2c3d4"},
                    {"distinct_id": "user-1", "device_token": "b2c3d4e5"},
                    {"distinct_id": "user-2", "device_token": "c3d4e5f6"},
                    {"distinct_id": "user-3", "device_token": "d4e5f6a7"},
                    {"distinct_id": "user-4", "device_token": "e5f6a7b8"},
                ],
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {
            "imported": 3,
            "dry_run": False,
            "failed": [
                {
                    "index": 4,
                    "distinct_id": "user-3",
                    "device_token_suffix": "e5f6a7",
                    "reason": "person_processing_disabled",
                    "detail": "Person processing is off for this person, so the device was not stored.",
                },
                {
                    "index": 3,
                    "distinct_id": "user-2",
                    "device_token_suffix": "d4e5f6",
                    "reason": "not_stored",
                    "detail": "Ingestion did not store this device. Send the row again.",
                },
            ],
            "failed_distinct_ids": ["user-2", "user-3"],
        }
        [call] = captured
        assert call["token"] == self.team.api_token
        assert call["process_person_profile"] is True
        first = call["events"][0]
        assert first["event"] == "$set"
        assert first["distinct_id"] == "user-1"
        # The digest is what deviceSubscriptionKey in the Node sender computes for "a1b2c3d4".
        stored = first["properties"]["$set"]
        assert set(stored) == {
            f"$device_push_subscription_{app_id}:7dcf407fa84a0e05",
            f"$device_push_binding_{app_id}:7dcf407fa84a0e05",
        }
        value = stored[f"$device_push_subscription_{app_id}:7dcf407fa84a0e05"]
        assert value != "a1b2c3d4"
        assert _TokenCipher().decrypt(value) == "a1b2c3d4"
        # An imported device counts as verified, so the sender delivers transactional pushes to it.
        assert stored[f"$device_push_binding_{app_id}:7dcf407fa84a0e05"] == encode_device_binding(
            self.team.id, app_id, "user-1", "a1b2c3d4"
        )
        assert len(call["events"]) == 5

    @parameterized.expand(
        [
            # The Node sender's tests check the same values, so the two stay in step.
            ("ascii", "user-1", "v1.4e420367e60507a341a7be189844d5de503e9d3f741c651164d58536048db9f9"),
            ("unicode", "usér-🚀", "v1.2c32f21be0ff66026c73206e0ddb065c39592d92ca67b81e86cec8a400f2e88b"),
        ]
    )
    def test_binding_matches_the_node_sender(self, _name: str, distinct_id: str, expected: str) -> None:
        assert encode_device_binding(7, "my-app", distinct_id, "a1b2c3d4") == expected

    @override_settings(WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRETS=[])
    def test_without_a_binding_key_the_device_is_stored_unverified(self) -> None:
        _create_person(team=self.team, distinct_ids=["user-1"])
        flush_persons_and_events()
        capture, captured = _capture_dropping(set(), {})
        with patch("posthog.api.integration_push_tokens.capture_batch_internal", side_effect=capture):
            response = self._import(self.firebase.id, [{"distinct_id": "user-1", "device_token": "a1b2c3d4"}])

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert list(captured[0]["events"][0]["properties"]["$set"]) == [
            "$device_push_subscription_example-project:7dcf407fa84a0e05"
        ]

    def test_a_retried_batch_reuses_its_event_ids(self) -> None:
        _create_person(team=self.team, distinct_ids=["user-1"])
        flush_persons_and_events()
        capture, captured = _capture_dropping(set())
        subscriptions = [{"distinct_id": "user-1", "device_token": "a1b2c3d4"}]
        with patch("posthog.api.integration_push_tokens.capture_batch_internal", side_effect=capture):
            for import_id in [
                None,
                None,
                "8f1a6f0e-2f4c-4b8e-9d55-3f0a3c2b1e10",
                "8f1a6f0e-2f4c-4b8e-9d55-3f0a3c2b1e10",
            ]:
                options = {"import_id": import_id} if import_id else {}
                assert self._import(self.apns.id, subscriptions, **options).status_code == status.HTTP_200_OK

        no_id_first, no_id_retry, first, retry = [call["events"][0]["event_uuid"] for call in captured]
        assert no_id_first != no_id_retry
        assert first == retry

    @parameterized.expand(
        [
            ("expo_on_apns", "apns", "ExponentPushToken[xxxxxxxxxxxxxxxxxxxxxx]"),
            ("expo_on_firebase", "firebase", "ExpoPushToken[xxxxxxxxxxxxxxxxxxxxxx]"),
            ("fcm_on_apns", "apns", "cK9dE2fGhIj:APA91bHqL0xYzExampleFcmRegistrationToken_-"),
            ("apns_on_firebase", "firebase", "ab" * 32),
        ]
    )
    def test_reports_a_token_of_the_wrong_kind(self, _name: str, kind: str, device_token: str) -> None:
        _create_person(team=self.team, distinct_ids=["user-1"])
        flush_persons_and_events()
        with patch("posthog.api.integration_push_tokens.capture_batch_internal") as capture:
            response = self._import(getattr(self, kind).id, [{"distinct_id": "user-1", "device_token": device_token}])
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["imported"] == 0
        assert [f["reason"] for f in response.json()["failed"]] == ["token_mismatch"]
        capture.assert_not_called()

    @parameterized.expand(
        [
            ("rejected_by_default", {}, 1, ["unknown_person"]),
            ("dry_run_reports_without_storing", {"dry_run": True}, 1, ["unknown_person"]),
            ("created_when_asked", {"create_missing_persons": True}, 2, []),
        ]
    )
    def test_a_distinct_id_with_no_person(
        self, _name: str, options: dict[str, bool], imported: int, reasons: list[str]
    ) -> None:
        _create_person(team=self.team, distinct_ids=["known"])
        flush_persons_and_events()
        capture, captured = _capture_dropping(set())
        with patch("posthog.api.integration_push_tokens.capture_batch_internal", side_effect=capture):
            response = self._import(
                self.apns.id,
                [
                    {"distinct_id": "known", "device_token": "a1b2c3d4"},
                    {"distinct_id": "from-other-platform", "device_token": "b2c3d4e5"},
                ],
                **options,
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["imported"] == imported
        assert [f["reason"] for f in response.json()["failed"]] == reasons
        stored = [event["distinct_id"] for call in captured for event in call["events"]]
        assert stored == ([] if options.get("dry_run") else ["known", "from-other-platform"][:imported])

    def test_a_repeated_row_reports_each_of_its_indexes(self) -> None:
        response = self._import(
            self.apns.id,
            [
                {"distinct_id": "nobody", "device_token": "a1b2c3d4"},
                {"distinct_id": "nobody", "device_token": "a1b2c3d4"},
            ],
            dry_run=True,
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [failure["index"] for failure in response.json()["failed"]] == [0, 1]

    def test_rejects_an_integration_that_is_not_a_push_channel(self) -> None:
        slack = Integration.objects.create(team=self.team, kind="slack", integration_id="T1", config={})
        with patch("posthog.api.integration_push_tokens.capture_batch_internal") as capture:
            response = self._import(slack.id, [{"distinct_id": "user-1", "device_token": "a1b2c3d4"}])
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        capture.assert_not_called()

    @parameterized.expand(
        [
            ("integration_only", ["integration:write"], status.HTTP_403_FORBIDDEN),
            ("with_person_write", ["integration:write", "person:write"], status.HTTP_200_OK),
        ]
    )
    def test_an_api_key_needs_person_write_to_import(self, _name: str, scopes: list[str], expected: int) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="t", user=self.user, secure_value=hash_key_value(token), scopes=scopes)
        self.client.logout()
        with patch("posthog.api.integration_push_tokens.capture_batch_internal") as capture:
            response = self.client.post(
                f"/api/environments/{self.team.pk}/integrations/{self.apns.id}/push_tokens/",
                {"subscriptions": [{"distinct_id": "user-1", "device_token": "a1b2c3d4"}], "dry_run": True},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        assert response.status_code == expected, response.json()
        capture.assert_not_called()

    def test_cannot_import_into_another_teams_channel(self) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="other"))
        other_apns = Integration.objects.create(
            team=other_team, kind="apns", integration_id="OTHER.app", config={"bundle_id": "com.other.app"}
        )
        with patch("posthog.api.integration_push_tokens.capture_batch_internal") as capture:
            response = self._import(other_apns.id, [{"distinct_id": "user-1", "device_token": "a1b2c3d4"}])
        assert response.status_code == status.HTTP_404_NOT_FOUND
        capture.assert_not_called()

    @parameterized.expand(
        [
            ("empty", []),
            ("too_many", [{"distinct_id": "u", "device_token": "t"}] * (MAX_SUBSCRIPTIONS_PER_REQUEST + 1)),
            ("missing_token", [{"distinct_id": "u"}]),
            ("blank_distinct_id", [{"distinct_id": "", "device_token": "t"}]),
            ("distinct_id_over_the_byte_limit", [{"distinct_id": "🎉" * 51, "device_token": "t"}]),
        ]
    )
    def test_rejects_invalid_rows_without_capturing(self, _name: str, subscriptions: list[dict[str, str]]) -> None:
        with patch("posthog.api.integration_push_tokens.capture_batch_internal") as capture:
            response = self._import(self.apns.id, subscriptions)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        capture.assert_not_called()
