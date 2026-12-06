from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework import status

from posthog.api.capture import CaptureInternalError
from posthog.models import User

from products.surveys.backend.api.survey import get_surveys_response
from products.surveys.backend.models import Survey, SurveyMemberParticipation

CAPTURE = "products.surveys.backend.members_only.service.capture_internal"
FLAG = "products.surveys.backend.members_only.service.posthoganalytics.feature_enabled"
STATS = "products.surveys.backend.members_only.service.fetch_per_question_stats"


class TestMembersOnlySurveysAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        flag = patch(FLAG, return_value=True)
        self.flag = flag.start()
        self.addCleanup(flag.stop)

    def _create(self, **overrides: Any) -> dict[str, Any]:
        response = self._post_survey(**overrides)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _post_survey(self, **overrides: Any) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            {
                "name": "Offsite retro day",
                "type": "external_survey",
                "questions": [{"type": "single_choice", "question": "Which day?", "choices": ["Monday", "Friday"]}],
                "start_date": "2026-01-01T00:00:00Z",
                "members_only": {},
                **overrides,
            },
            format="json",
        )

    def _respond(self, survey: dict[str, Any], **body: Any) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/survey_member_responses/{survey['id']}/respond/",
            {"answers": [{"question_id": survey["questions"][0]["id"], "value": "Friday"}], **body},
            format="json",
        )

    def test_flag_off_blocks_the_setting_and_the_response_api(self) -> None:
        survey = self._create()
        self.flag.return_value = False

        assert self._post_survey().status_code == status.HTTP_400_BAD_REQUEST
        assert self._respond(survey).status_code == status.HTTP_403_FORBIDDEN

    def test_members_only_survey_is_absent_from_the_public_sdk_payload_and_the_public_page(self) -> None:
        survey = self._create()

        assert survey["members_only"] == {
            "anonymity": "respondent_choice",
            "allow_multiple_responses": False,
            "show_results_to_respondents": True,
        }
        assert get_surveys_response(self.team)["surveys"] == []
        self.client.logout()
        page = self.client.get(f"/external_surveys/{survey['id']}")
        assert page.status_code == status.HTTP_302_FOUND
        assert page["Location"].endswith(f"/project/{self.team.id}/surveys/{survey['id']}/respond")
        assert "Which day?" not in page.content.decode()

    def test_removing_the_setting_opens_the_survey_to_anyone_with_the_link(self) -> None:
        survey = self._create()

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey['id']}/", {"members_only": None}, format="json"
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert updated.json()["members_only"] is None
        assert self.client.get(f"/external_surveys/{survey['id']}").status_code == status.HTTP_200_OK
        assert self._respond(survey).status_code == status.HTTP_404_NOT_FOUND

    def test_survey_without_the_setting_keeps_its_public_page(self) -> None:
        survey = self._create(members_only=None)

        assert survey["members_only"] is None
        assert self.client.get(f"/external_surveys/{survey['id']}").status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("popover_survey", {"type": "popover"}),
            (
                "link_question",
                {"questions": [{"type": "link", "question": "Read this", "link": "https://example.com"}]},
            ),
        ]
    )
    def test_setting_is_refused_for(self, _name: str, overrides: dict[str, Any]) -> None:
        response = self._post_survey(**overrides)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "members_only"
        assert not Survey.objects.filter(team=self.team).exists()

    @patch(CAPTURE)
    def test_anonymous_response_stores_no_link_to_the_respondent(self, capture: MagicMock) -> None:
        capture.return_value.succeeded.return_value = True
        survey = self._create()

        response = self._respond(survey)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json() == {"accepted": True, "anonymous": True}
        sent = capture.call_args.kwargs
        question_id = survey["questions"][0]["id"]
        assert sent["token"] == self.team.api_token
        assert sent["properties"][f"$survey_response_{question_id}"] == "Friday"
        assert sent["properties"]["$survey_id"] == survey["id"]
        assert sent["distinct_id"] not in {str(self.user.distinct_id), str(self.user.uuid), self.user.email}
        assert sent["process_person_profile"] is False
        assert UUID(sent["event_uuid"]).version == 4
        assert (sent["timestamp"].minute, sent["timestamp"].second, sent["timestamp"].microsecond) == (0, 0, 0)
        assert self.user.email not in str(sent)
        participation = SurveyMemberParticipation.objects.for_team(self.team.id).get(survey_id=survey["id"])
        assert participation.user_id == self.user.id
        assert participation.id.version == 4
        assert {field.name for field in SurveyMemberParticipation._meta.fields} == {"id", "team", "survey", "user"}

    @patch(CAPTURE)
    def test_named_response_is_attributed_to_the_respondent(self, capture: MagicMock) -> None:
        capture.return_value.succeeded.return_value = True
        survey = self._create()

        response = self._respond(survey, anonymous=False)

        assert response.json() == {"accepted": True, "anonymous": False}
        assert capture.call_args.kwargs["distinct_id"] == str(self.user.distinct_id)

    @patch(CAPTURE)
    def test_second_response_is_refused_and_not_captured(self, capture: MagicMock) -> None:
        capture.return_value.succeeded.return_value = True
        survey = self._create()
        self._respond(survey)

        response = self._respond(survey)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == "already_responded"
        assert capture.call_count == 1

    @patch(CAPTURE, side_effect=CaptureInternalError("capture is down"))
    def test_failed_capture_lets_the_respondent_try_again(self, _capture: MagicMock) -> None:
        survey = self._create()

        response = self._respond(survey)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert not SurveyMemberParticipation.objects.for_team(self.team.id).filter(survey_id=survey["id"]).exists()

    @patch(CAPTURE)
    def test_invalid_answer_is_refused_before_anything_is_stored(self, capture: MagicMock) -> None:
        survey = self._create()

        response = self.client.post(
            f"/api/projects/{self.team.id}/survey_member_responses/{survey['id']}/respond/",
            {"answers": [{"question_id": survey["questions"][0]["id"], "value": "Sunday"}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        capture.assert_not_called()
        assert not SurveyMemberParticipation.objects.for_team(self.team.id).filter(survey_id=survey["id"]).exists()

    @patch(STATS, return_value=[])
    @patch(CAPTURE)
    def test_results_stay_hidden_until_enough_people_respond(self, capture: MagicMock, stats: MagicMock) -> None:
        capture.return_value.succeeded.return_value = True
        survey = self._create()
        self._respond(survey)
        url = f"/api/projects/{self.team.id}/survey_member_responses/{survey['id']}/results/"

        hidden = self.client.get(url).json()

        assert hidden == {"respondent_count": 1, "hidden_reason": "too_few_respondents", "questions": []}
        stats.assert_not_called()

        for index in range(2):
            other = User.objects.create_and_join(self.organization, f"colleague{index}@example.com", "password")
            SurveyMemberParticipation.objects.for_team(self.team.id).create(
                team_id=self.team.id, survey_id=survey["id"], user=other
            )

        shown = self.client.get(url).json()

        assert (shown["respondent_count"], shown["hidden_reason"]) == (3, None)
        stats.assert_called_once()
