import re
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Optional, cast

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest.mock import ANY, MagicMock, patch

from django.test import SimpleTestCase, override_settings

from nanoid import generate
from parameterized import parameterized
from rest_framework import serializers, status

from posthog.hogql.constants import DEFAULT_RETURNED_ROWS

from posthog.api.test.test_personal_api_keys import PersonalAPIKeysBaseTest
from posthog.constants import DEFAULT_SURVEY_APPEARANCE, AvailableFeature
from posthog.models import Team
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.file_system import FileSystem
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.test.persons import create_person

from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.approvals.backend.models import ApprovalPolicy, ChangeRequest
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.cohorts.backend.models.team_access import (
    RealtimeCohortAccessPurpose,
    RealtimeCohortLevel,
    RealtimeCohortTeamAccess,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.product_analytics.backend.facade.models import Insight
from products.product_tours.backend.models import ProductTour
from products.surveys.backend.api.survey import (
    SURVEY_APPEARANCE_HTML_FIELDS,
    SurveyAppearanceSchemaSerializer,
    SurveyOpenQuestionSchemaSerializer,
    SurveySerializerCreateUpdateOnly,
    get_survey_api_translations,
    get_surveys_response,
    nh3_clean_with_allow_list,
    normalize_survey_appearance,
    sync_survey_flags_active_state,
)
from products.surveys.backend.facade.api import existing_survey_ids
from products.surveys.backend.models import MAX_ITERATION_COUNT, Survey, SurveyResponseArchive


class TestSurvey(APIBaseTest):
    def test_can_create_basic_survey(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What do you think of the new notebooks feature?",
                    }
                ],
                "targeting_flag_filters": None,
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["description"] == "Get feedback on the new notebooks feature"
        assert response_data["type"] == "popover"
        assert response_data["schedule"] == "once"
        assert response_data["enable_partial_responses"] is False
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What do you think of the new notebooks feature?",
            }
        ]
        assert response_data["created_by"]["id"] == self.user.id

    @parameterized.expand(
        [
            (
                "no_appearance",
                None,
                None,
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thank you for your feedback!"},
            ),
            (
                "partial_appearance",
                {"backgroundColor": "#ffffff"},
                None,
                {
                    "backgroundColor": "#ffffff",
                    "displayThankYouMessage": True,
                    "thankYouMessageHeader": "Thank you for your feedback!",
                },
            ),
            ("explicit_opt_out", {"displayThankYouMessage": False}, None, {"displayThankYouMessage": False}),
            (
                "team_default",
                None,
                {"thankYouMessageHeader": "Thanks from the team"},
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thanks from the team"},
            ),
            (
                "team_header_html_is_sanitized",
                None,
                {"thankYouMessageHeader": "<script>alert(1)</script>Thanks"},
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thanks"},
            ),
            (
                "team_appearance_not_an_object",
                None,
                "dark",
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thank you for your feedback!"},
            ),
            (
                "team_null_values",
                None,
                {"displayThankYouMessage": None, "thankYouMessageHeader": None},
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thank you for your feedback!"},
            ),
        ]
    )
    def test_create_defaults_thank_you_screen(
        self, _name: str, appearance: dict | None, team_appearance: dict | str | None, expected: dict
    ) -> None:
        if team_appearance:
            self.team.survey_config = {"appearance": team_appearance}
            self.team.save(update_fields=["survey_config"])
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Hosted survey",
                "type": "external_survey",
                "questions": [{"type": "open", "question": "How was it?"}],
                "appearance": appearance,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["appearance"].items() >= expected.items()
        stored_appearance = Survey.objects.get(id=response.json()["id"]).appearance
        assert stored_appearance is not None
        assert stored_appearance.items() >= expected.items()

    def test_can_create_survey_with_translations(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Customer feedback survey",
                "description": "Help us improve",
                "type": "popover",
                "questions": [
                    {
                        "type": "rating",
                        "question": "How satisfied are you?",
                        "description": "Please rate your experience",
                        "buttonText": "Submit",
                        "lowerBoundLabel": "Not satisfied",
                        "upperBoundLabel": "Very satisfied",
                        "translations": {
                            "es": {
                                "question": "¿Qué tan satisfecho estás?",
                                "description": "Por favor califica tu experiencia",
                                "buttonText": "Enviar",
                                "lowerBoundLabel": "No satisfecho",
                                "upperBoundLabel": "Muy satisfecho",
                            },
                            "fr": {
                                "question": "Êtes-vous satisfait?",
                                "buttonText": "Soumettre",
                            },
                        },
                    },
                    {
                        "type": "multiple_choice",
                        "question": "What features do you use?",
                        "choices": ["Analytics", "Feature Flags"],
                        "translations": {
                            "es": {
                                "question": "¿Qué funciones usas?",
                                "choices": ["Analítica", "Feature Flags"],
                            },
                        },
                    },
                ],
                "translations": {
                    "es": {
                        "name": "Encuesta de comentarios",
                        "description": "Ayúdanos a mejorar",
                    },
                    "fr": {
                        "name": "Enquête de satisfaction",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        survey = Survey.objects.get(id=response.json()["id"])

        # Verify survey-level translations
        assert survey.translations is not None
        assert survey.translations["es"]["name"] == "Encuesta de comentarios"
        assert survey.translations["fr"]["name"] == "Enquête de satisfaction"

        # Verify inline question translations
        questions = cast(list[dict[str, Any]], survey.questions)
        assert questions[0]["translations"]["es"]["question"] == "¿Qué tan satisfecho estás?"
        assert questions[0]["translations"]["fr"]["question"] == "Êtes-vous satisfait?"
        assert questions[1]["translations"]["es"]["choices"] == ["Analítica", "Feature Flags"]

    @parameterized.expand(
        [
            ("empty_string", "", False),
            ("absent", None, False),
            ("valid_url", "https://posthog.com/docs", True),
        ]
    )
    def test_link_question_translation_allows_empty_link(
        self, _name: str, translation_link: Optional[str], expect_link_present: bool
    ) -> None:
        translation: dict[str, Any] = {"question": "Mira nuestra documentación"}
        if translation_link is not None:
            translation["link"] = translation_link
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Link survey with translations",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "question": "Check out our docs",
                        "link": "https://posthog.com",
                        "translations": {
                            "es": translation,
                        },
                    },
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        survey = Survey.objects.get(id=response.json()["id"])
        questions = cast(list[dict[str, Any]], survey.questions)

        es_translation = questions[0]["translations"]["es"]
        assert es_translation["question"] == "Mira nuestra documentación"
        if expect_link_present:
            assert es_translation.get("link") == translation_link
        else:
            assert "link" not in es_translation

    def test_translation_language_codes_are_normalized(self) -> None:
        """BCP-47-ish codes are normalized to lowercase + hyphenated on save."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Customer feedback survey",
                "description": "Help us improve",
                "type": "popover",
                "questions": [
                    {
                        "type": "single_choice",
                        "question": "How satisfied are you?",
                        "choices": ["Happy", "Unhappy"],
                        "translations": {
                            "RO-ro": {
                                "question": "Cat de multumit esti?",
                                "choices": ["Multumit", "Nemultumit"],
                            },
                        },
                    }
                ],
                "translations": {
                    "Ro_RO": {
                        "name": "Sondaj de feedback",
                        "thankYouMessageHeader": "Multumim!",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        survey = Survey.objects.get(id=response.json()["id"])
        questions = cast(list[dict[str, Any]], survey.questions)

        assert survey.translations is not None
        assert "ro-ro" in survey.translations
        assert survey.translations["ro-ro"]["name"] == "Sondaj de feedback"
        assert "ro-ro" in questions[0]["translations"]
        assert questions[0]["translations"]["ro-ro"]["question"] == "Cat de multumit esti?"

    @parameterized.expand(
        [
            ("default_sentinel", "default", "translation_language_reserved"),
            ("language_name_alias", "english", "translation_language_invalid"),
            ("empty_subtag", "", "translation_language_empty"),
            ("includes_invalid_chars", "en US", "translation_language_invalid"),
            ("non_bcp47_word", "custom-customer-locale", "translation_language_invalid"),
        ]
    )
    def test_translation_rejects_invalid_language_codes(self, _name: str, lang_code: str, expected_code: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Question?"}],
                "translations": {lang_code: {"name": "Translated"}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "translation" in response.json()["detail"].lower()
        assert response.json()["code"] == expected_code

    @parameterized.expand(
        [
            (
                "survey_level",
                {"translations": {"en": {"name": "Translated"}}},
                "Survey translation: 'en'",
            ),
            (
                "question_level",
                {"questions": [{"type": "open", "question": "Question?", "translations": {"EN": {"question": "Hi"}}}]},
                "Question 1 translation: 'EN'",
            ),
        ]
    )
    def test_translation_rejects_base_language_collision(self, _name: str, payload: dict, context: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Question?"}],
                **payload,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["detail"] == (
            f"{context} matches the survey's base language ('en'), so the untranslated text already covers it. "
            "Remove this translation, or set base_language to the language the untranslated text is written in."
        )
        assert response.json()["code"] == "translation_language_matches_base"

    def test_survey_defaults_to_english_base_language(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Question?"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["base_language"] == "en"
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.base_language == "en"

    def test_can_set_non_english_base_language(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Encuesta",
                "type": "popover",
                "base_language": "es-MX",
                "questions": [{"type": "open", "question": "¿Cómo estás?"}],
                "translations": {"en": {"name": "Survey"}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["base_language"] == "es-mx"
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.translations is not None
        assert "en" in survey.translations

    def test_base_language_rejects_invalid_value(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "base_language": "english",
                "questions": [{"type": "open", "question": "Question?"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_legacy_translation_keys_are_preserved_on_unrelated_update(self) -> None:
        """A survey with pre-existing bad keys can still be saved as long as the bad entries are not modified."""
        survey = Survey.objects.create(
            team=self.team,
            name="Legacy survey",
            type="popover",
            base_language="en",
            questions=[{"type": "open", "id": "q1", "question": "Question?"}],
            translations={
                "default": {"name": "Should never have been a key"},
                "es": {"name": "Encuesta válida"},
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"name": "Renamed"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        survey.refresh_from_db()
        assert survey.translations is not None
        assert survey.translations.get("default") == {"name": "Should never have been a key"}
        assert survey.translations.get("es") == {"name": "Encuesta válida"}

    def test_legacy_translation_keys_can_still_be_edited(self) -> None:
        """Edits to a survey with legacy keys go through — content can change for grandfathered keys."""
        survey = Survey.objects.create(
            team=self.team,
            name="Legacy survey",
            type="popover",
            base_language="en",
            questions=[{"type": "open", "id": "q1", "question": "Question?"}],
            translations={"default": {"name": "Old text"}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"translations": {"default": {"name": "Edited text"}}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        survey.refresh_from_db()
        assert survey.translations is not None
        assert survey.translations["default"] == {"name": "Edited text"}

    def test_new_bad_keys_still_rejected_on_legacy_survey(self) -> None:
        """A legacy survey can keep its bad keys but cannot accumulate new ones."""
        survey = Survey.objects.create(
            team=self.team,
            name="Legacy survey",
            type="popover",
            base_language="en",
            questions=[{"type": "open", "id": "q1", "question": "Question?"}],
            translations={"default": {"name": "Old text"}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "translations": {
                    "default": {"name": "Old text"},
                    "english": {"name": "Newly added bad key"},
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "english" in response.json()["detail"].lower()

    def test_new_translation_collides_with_legacy_case_variant(self) -> None:
        """Adding a new 'en' translation alongside a legacy 'EN' key is rejected as a normalization collision."""
        survey = Survey.objects.create(
            team=self.team,
            name="Legacy survey",
            type="popover",
            base_language="es",
            questions=[{"type": "open", "id": "q1", "question": "Question?"}],
            translations={"EN": {"name": "Legacy uppercase"}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "translations": {
                    "EN": {"name": "Legacy uppercase"},
                    "en": {"name": "New lowercase"},
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "collides" in response.json()["detail"].lower()

    @parameterized.expand(
        [
            (
                "survey_level",
                {
                    "questions": [{"type": "open", "id": "q1", "question": "Question?"}],
                    "translations": {"fr": {"name": "French"}},
                },
            ),
            (
                "question_level",
                {
                    "questions": [
                        {
                            "type": "open",
                            "id": "q1",
                            "question": "Question?",
                            "translations": {"fr": {"question": "Q?"}},
                        }
                    ]
                },
            ),
        ]
    )
    def test_base_language_change_rejects_collision_with_existing_translation(
        self, _name: str, translated_fields: dict
    ) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Multi-language survey",
            type="popover",
            base_language="en",
            **translated_fields,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"base_language": "fr"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "base_language" in response.json() or "translation" in response.content.decode().lower()
        assert response.json()["code"] == "translation_language_matches_base"

    @parameterized.expand(
        [
            (
                "survey_level",
                {
                    "questions": [{"type": "open", "id": "q1", "question": "Question?"}],
                    "translations": {"en": {"name": "Legacy"}},
                },
            ),
            (
                "question_level",
                {
                    "questions": [
                        {
                            "type": "open",
                            "id": "q1",
                            "question": "Question?",
                            "translations": {"en": {"question": "Q?"}},
                        }
                    ]
                },
            ),
        ]
    )
    def test_unchanged_base_language_keeps_legacy_translations_editable(
        self, _name: str, translated_fields: dict
    ) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Legacy survey",
            type="popover",
            base_language="en",
            **translated_fields,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"base_language": "EN", "name": "Renamed"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    @parameterized.expand(
        [
            ("running", {"start_date": datetime(2026, 1, 1, tzinfo=UTC)}, True),
            ("draft", {}, False),
            (
                "stopped",
                {"start_date": datetime(2026, 1, 1, tzinfo=UTC), "end_date": datetime(2026, 2, 1, tzinfo=UTC)},
                False,
            ),
            ("archived", {"start_date": datetime(2026, 1, 1, tzinfo=UTC), "archived": True}, False),
            (
                "external",
                {"start_date": datetime(2026, 1, 1, tzinfo=UTC), "type": Survey.SurveyType.EXTERNAL_SURVEY},
                False,
            ),
        ]
    )
    def test_sdk_payload_only_includes_running_in_app_surveys(
        self, _name: str, survey_fields: dict[str, Any], expected_in_payload: bool
    ) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Lifecycle survey",
            questions=[{"type": "open", "id": "q1", "question": "How are you?"}],
            **{"type": "popover", **survey_fields},
        )

        payload_ids = {str(item["id"]) for item in get_surveys_response(self.team)["surveys"]}

        assert (str(survey.id) in payload_ids) is expected_in_payload

    def test_sdk_payload_orders_surveys_by_launch_date(self) -> None:
        # SDKs break display ties by payload order, so it must be deterministic:
        # oldest launch first, then created_at, then id.
        def create_survey(name: str, start_date: datetime, created_at: datetime) -> Survey:
            survey = Survey.objects.create(
                team=self.team,
                name=name,
                type="popover",
                start_date=start_date,
                questions=[{"type": "open", "id": "q1", "question": "How are you?"}],
            )
            Survey.objects.filter(id=survey.id).update(created_at=created_at)
            return survey

        launched_last = create_survey(
            "Launched last", datetime(2026, 1, 3, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
        )
        launched_first = create_survey(
            "Launched first", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
        )
        tie_created_second = create_survey(
            "Tie created second", datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
        )
        tie_created_first = create_survey(
            "Tie created first", datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
        )
        full_tie_a = create_survey("Full tie a", datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
        full_tie_b = create_survey("Full tie b", datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
        id_tie_first, id_tie_second = sorted([full_tie_a, full_tie_b], key=lambda survey: str(survey.id))

        payload_ids = [str(item["id"]) for item in get_surveys_response(self.team)["surveys"]]

        assert payload_ids == [
            str(survey.id)
            for survey in [
                launched_first,
                tie_created_first,
                tie_created_second,
                id_tie_first,
                id_tie_second,
                launched_last,
            ]
        ]

    def test_sdk_payload_sanitizes_stored_survey_html(self) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Survey with formatted intro",
            type="popover",
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
            questions=[
                {
                    "type": "link",
                    "id": "q1",
                    "question": '<strong>How are you?</strong><img src="invalid" onerror="void 0">',
                    "description": '<strong>Details</strong><img src="invalid" onerror="void 0">',
                    "descriptionContentType": "html",
                    "link": "javascript:alert(1)",
                    "translations": {
                        "es": {"description": '<strong>Detalles</strong><img src="invalid" onerror="void 0">'}
                    },
                }
            ],
            appearance={"introScreenDescription": '<strong>Welcome</strong><img src="invalid" onerror="void 0">'},
            translations={
                "es": {
                    "thankYouMessageDescription": '<strong>Gracias</strong><img src="invalid" onerror="void 0">',
                    "introScreenDescription": '<strong>Bienvenido</strong><img src="invalid" onerror="void 0">',
                }
            },
        )

        payload = get_surveys_response(self.team)
        serialized_survey = next(item for item in payload["surveys"] if str(item["id"]) == str(survey.id))

        assert "<strong>Welcome</strong>" in serialized_survey["appearance"]["introScreenDescription"]
        assert "<strong>Details</strong>" in serialized_survey["questions"][0]["description"]
        assert "link" not in serialized_survey["questions"][0]
        assert "<strong>Detalles</strong>" in serialized_survey["questions"][0]["translations"]["es"]["description"]
        assert "<strong>Gracias</strong>" in serialized_survey["translations"]["es"]["thankYouMessageDescription"]
        assert "<strong>Bienvenido</strong>" in serialized_survey["translations"]["es"]["introScreenDescription"]
        assert "onerror" not in json.dumps(serialized_survey)

    def test_detail_payload_sanitizes_stored_survey_html(self) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Survey with stored appearance text",
            type="popover",
            questions=[
                {
                    "type": "open",
                    "id": "q1",
                    "question": "How are you?",
                    "description": '<strong>Details</strong><img src="invalid" onerror="void 0">',
                    "descriptionContentType": "html",
                }
            ],
            appearance={"introScreenDescription": '<strong>Welcome</strong><img src="invalid" onerror="void 0">'},
            translations={
                "es": {
                    "thankYouMessageDescription": '<strong>Gracias</strong><img src="invalid" onerror="void 0">',
                    "introScreenDescription": '<strong>Bienvenido</strong><img src="invalid" onerror="void 0">',
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert "<strong>Welcome</strong>" in response.json()["appearance"]["introScreenDescription"]
        assert "<strong>Details</strong>" in response.json()["questions"][0]["description"]
        assert "<strong>Gracias</strong>" in response.json()["translations"]["es"]["thankYouMessageDescription"]
        assert "<strong>Bienvenido</strong>" in response.json()["translations"]["es"]["introScreenDescription"]
        assert "onerror" not in json.dumps(response.json())

    def test_sdk_payload_strips_non_runtime_question_fields(self) -> None:
        self.team.survey_config = {"appearance": {"backgroundColor": "black"}}
        self.team.save(update_fields=["survey_config"])
        survey = Survey.objects.create(
            team=self.team,
            name="Q-level legacy",
            type="popover",
            base_language="en",
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
            questions=[
                {
                    "id": "q1",
                    "type": "open",
                    "question": "How are you?",
                    "isNpsQuestion": True,
                    "translations": {
                        "es": {"question": "¿Cómo estás?"},
                        "default": {"question": "Should be dropped"},
                        "english": {"question": "Should be dropped"},
                        "EN-us": {"question": "Normalized to en-us"},
                    },
                },
                {
                    "id": "q2",
                    "type": "open",
                    "question": "Anything else?",
                    "translations": {
                        "default": {"question": "Should be dropped"},
                        "en": {"question": "Same as base, should be dropped"},
                    },
                },
            ],
        )

        response = get_surveys_response(self.team)
        assert set(response) == {"surveys"}
        payload = next(item for item in response["surveys"] if str(item["id"]) == str(survey.id))
        assert "base_language" not in payload
        assert "isNpsQuestion" not in payload["questions"][0]
        q_translations = payload["questions"][0]["translations"]
        assert "es" in q_translations
        assert "en-us" in q_translations
        assert "default" not in q_translations
        assert "english" not in q_translations
        assert "translations" not in payload["questions"][1]

    def test_sdk_payload_strips_invalid_translation_keys(self) -> None:
        result = get_survey_api_translations(
            {
                "es": {"name": "Hola"},
                "default": {"name": "Should be dropped"},
                "en": {"name": "Same as base, should be dropped"},
                "EN-us": {"name": "Normalized to en-us"},
            },
            base_language="en",
        )

        assert result is not None
        assert "es" in result
        assert "en-us" in result
        assert "default" not in result
        assert "en" not in result

    def test_sdk_payload_keeps_appearance_translation_fields(self) -> None:
        appearance_fields = {
            "introScreenHeader": "Bienvenido",
            "introScreenDescription": "Dos preguntas rápidas",
            "introScreenButtonText": "Comenzar",
            "submitButtonText": "Enviar",
            "backButtonText": "Atrás",
            "skipButtonText": "Omitir",
        }

        result = get_survey_api_translations(
            {"es": {**appearance_fields, "unknownField": "dropped"}}, base_language="en"
        )

        assert result == {"es": appearance_fields}

    @override_settings(CLOUD_DEPLOYMENT="US", GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.generate_survey_translation")
    def test_generate_translations_returns_draft_patch(self, mock_generate_survey_translation):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        survey = Survey.objects.create(
            team=self.team,
            name="Customer feedback",
            type="popover",
            questions=[
                {
                    "id": "question-1",
                    "type": "rating",
                    "question": "How satisfied are you?",
                    "lowerBoundLabel": "Not satisfied",
                    "upperBoundLabel": "Very satisfied",
                }
            ],
        )
        mock_generate_survey_translation.return_value = (
            {"pt-BR": {"name": "Feedback do cliente"}},
            [{"id": "question-1", "translations": {"pt-BR": {"question": "Quão satisfeito você está?"}}}],
            ["translations.pt-BR.name", "questions.0.translations.pt-BR.question"],
            "trace-1",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/generate_translations/",
            data={
                "target_language": "pt-BR",
                "survey": {
                    "name": "Draft feedback",
                    "linked_flag": None,
                    "questions": survey.questions,
                    "appearance": {"allowGoBack": True, "backButtonText": "Go back", "position": "right"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["translations"]["pt-BR"]["name"] == "Feedback do cliente"
        assert response.json()["generated_field_paths"] == [
            "translations.pt-BR.name",
            "questions.0.translations.pt-BR.question",
        ]
        assert mock_generate_survey_translation.call_args.kwargs["survey"]["name"] == "Draft feedback"
        assert "linked_flag" not in mock_generate_survey_translation.call_args.kwargs["survey"]
        assert mock_generate_survey_translation.call_args.kwargs["survey"]["appearance"] == {
            "backButtonText": "Go back"
        }
        # source_language falls back to the survey's base_language when not provided
        assert mock_generate_survey_translation.call_args.kwargs["source_language"] == "en"

    @override_settings(CLOUD_DEPLOYMENT="US", GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.generate_survey_translation")
    def test_generate_translations_uses_survey_base_language_as_source(self, mock_generate_survey_translation) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        survey = Survey.objects.create(
            team=self.team,
            name="Encuesta",
            type="popover",
            base_language="es",
            questions=[{"id": "q1", "type": "open", "question": "¿Cómo estás?"}],
        )
        mock_generate_survey_translation.return_value = ({}, [], [], "trace-2")

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/generate_translations/",
            data={"target_language": "pt-BR"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_generate_survey_translation.call_args.kwargs["source_language"] == "es"

    @override_settings(CLOUD_DEPLOYMENT="US", GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.generate_survey_translation")
    def test_generate_translations_requires_ai_data_processing_approval(self, mock_generate_survey_translation):
        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        survey = Survey.objects.create(team=self.team, name="Customer feedback", type="popover", questions=[])

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/generate_translations/",
            data={"target_language": "pt-BR"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_generate_survey_translation.assert_not_called()

    @override_settings(CLOUD_DEPLOYMENT="US", GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.generate_survey_translation")
    def test_generate_translations_enforces_object_access_control(self, mock_generate_survey_translation):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()

        user2 = self._create_user("survey2@posthog.com", level=OrganizationMembership.Level.MEMBER)
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="secret survey",
            type="popover",
            questions=[],
        )
        AccessControl.objects.create(resource="survey", resource_id=survey.id, team=self.team, access_level="none")
        mock_generate_survey_translation.return_value = ({}, [], [], "trace-id")

        self.client.force_login(user2)
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/generate_translations/",
            data={
                "target_language": "pt-BR",
                "survey": {"name": "Draft", "questions": []},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        mock_generate_survey_translation.assert_not_called()

    @override_settings(CLOUD_DEPLOYMENT="US", GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.generate_survey_translation")
    def test_generate_translations_rejects_cross_organization_survey_id(self, mock_generate_survey_translation):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])

        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        other_survey = Survey.objects.create(
            team=other_team,
            name="foreign survey",
            type="popover",
            questions=[],
        )
        mock_generate_survey_translation.return_value = ({}, [], [], "trace-id")

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{other_survey.id}/generate_translations/",
            data={
                "target_language": "pt-BR",
                "survey": {"name": "Draft", "questions": []},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        mock_generate_survey_translation.assert_not_called()

    def test_can_create_survey_without_translations(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Basic survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "How are you?"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.translations is None
        questions = cast(list[dict[str, Any]], survey.questions)
        assert "translations" not in questions[0]

    def test_can_remove_survey_translations(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Translated survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Feedback?"}],
                "translations": {"es": {"name": "Encuesta traducida"}},
            },
            format="json",
        )
        survey_id = create_response.json()["id"]

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={"translations": None},
            format="json",
        )

        assert update_response.status_code == status.HTTP_200_OK
        survey = Survey.objects.get(id=survey_id)
        assert survey.translations is None

    def test_choices_array_length_mismatch_rejected(self):
        """Prevent partial translations by ensuring choices array lengths match"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "single_choice",
                        "question": "Pick one",
                        "choices": ["Option A", "Option B", "Option C"],
                        "translations": {
                            "es": {
                                "question": "Elige uno",
                                "choices": ["Opción A", "Opción B"],  # Only 2 instead of 3
                            },
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "2 choices" in response.json()["detail"]
        assert "3 choices" in response.json()["detail"]
        assert "partial translations" in response.json()["detail"]

    def test_survey_level_translations_sanitize_html(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Question?"}],
                "translations": {
                    "es": {
                        "name": "<script>alert('xss')</script>Título",
                        "description": "<b>Bold</b> <script>evil()</script>",
                        "thankYouMessageHeader": "<i>Gracias</i><script>xss()</script>",
                        "thankYouMessageDescription": "<em>Apreciamos tu respuesta</em><script>bad()</script>",
                        "thankYouMessageCloseButtonText": "<strong>Cerrar</strong><script>evil()</script>",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.translations is not None
        assert "<script>" not in survey.translations["es"]["name"]
        assert "Título" in survey.translations["es"]["name"]
        assert "<b>Bold</b>" in survey.translations["es"]["description"]
        assert "<script>" not in survey.translations["es"]["description"]
        assert "<i>Gracias</i>" in survey.translations["es"]["thankYouMessageHeader"]
        assert "<script>" not in survey.translations["es"]["thankYouMessageHeader"]
        assert "<em>Apreciamos tu respuesta</em>" in survey.translations["es"]["thankYouMessageDescription"]
        assert "<script>" not in survey.translations["es"]["thankYouMessageDescription"]
        assert "<strong>Cerrar</strong>" in survey.translations["es"]["thankYouMessageCloseButtonText"]
        assert "<script>" not in survey.translations["es"]["thankYouMessageCloseButtonText"]

    @parameterized.expand(
        [
            ("introScreenHeader",),
            ("introScreenDescription",),
            ("introScreenButtonText",),
            ("submitButtonText",),
            ("backButtonText",),
            ("skipButtonText",),
        ]
    )
    def test_appearance_translations_are_persisted_and_sanitized(self, field: str):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Question?"}],
                "translations": {"es": {field: "<em>Bienvenido</em><script>xss()</script>"}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.translations is not None
        assert "<em>Bienvenido</em>" in survey.translations["es"][field]
        assert "<script>" not in survey.translations["es"][field]

    def test_inline_question_translations_sanitize_all_fields(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "rating",
                        "question": "Rate us",
                        "description": "Please rate",
                        "buttonText": "Submit",
                        "lowerBoundLabel": "Bad",
                        "upperBoundLabel": "Good",
                        "translations": {
                            "es": {
                                "question": "<i>¿Califica?</i><script>xss()</script>",
                                "description": "<b>Por favor</b><script>bad()</script>",
                                "buttonText": "<strong>Enviar</strong><script>evil()</script>",
                                "lowerBoundLabel": "<em>Malo</em><script>x()</script>",
                                "upperBoundLabel": "<u>Bueno</u><script>y()</script>",
                            },
                        },
                    },
                    {
                        "type": "link",
                        "question": "Click",
                        "link": "https://example.com",
                        "translations": {
                            "es": {
                                "link": "https://ejemplo.com",
                            },
                        },
                    },
                    {
                        "type": "single_choice",
                        "question": "Choose",
                        "choices": ["A", "B"],
                        "translations": {
                            "es": {
                                "choices": [
                                    "<b>Opción A</b>",
                                    "<script>alert('xss')</script>Opción B",
                                ],
                            },
                        },
                    },
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.questions is not None

        q0_es = survey.questions[0]["translations"]["es"]
        assert "<i>¿Califica?</i>" in q0_es["question"]
        assert "<script>" not in q0_es["question"]
        assert "<b>Por favor</b>" in q0_es["description"]
        assert "<script>" not in q0_es["description"]
        assert "<strong>Enviar</strong>" in q0_es["buttonText"]
        assert "<script>" not in q0_es["buttonText"]
        assert "<em>Malo</em>" in q0_es["lowerBoundLabel"]
        assert "<script>" not in q0_es["lowerBoundLabel"]
        assert "<u>Bueno</u>" in q0_es["upperBoundLabel"]
        assert "<script>" not in q0_es["upperBoundLabel"]

        q1_es = survey.questions[1]["translations"]["es"]
        assert q1_es["link"] == "https://ejemplo.com"

        q2_es = survey.questions[2]["translations"]["es"]
        assert "<b>Opción A</b>" in q2_es["choices"][0]
        assert "<script>" not in q2_es["choices"][1]
        assert "Opción B" in q2_es["choices"][1]

    def test_question_fields_sanitize_all_top_level_translatable_fields(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "rating",
                        "question": "<i>Rate us</i><script>xss()</script>",
                        "description": "<b>Please rate</b><script>bad()</script>",
                        "buttonText": "<strong>Submit</strong><script>evil()</script>",
                        "lowerBoundLabel": "<em>Bad</em><script>x()</script>",
                        "upperBoundLabel": "<u>Good</u><script>y()</script>",
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.questions is not None

        question = survey.questions[0]
        assert "<i>Rate us</i>" in question["question"]
        assert "<script>" not in question["question"]
        assert "<b>Please rate</b>" in question["description"]
        assert "<script>" not in question["description"]
        assert "<strong>Submit</strong>" in question["buttonText"]
        assert "<script>" not in question["buttonText"]
        assert "<em>Bad</em>" in question["lowerBoundLabel"]
        assert "<script>" not in question["lowerBoundLabel"]
        assert "<u>Good</u>" in question["upperBoundLabel"]
        assert "<script>" not in question["upperBoundLabel"]

    def test_translated_link_validation(self):
        # Test invalid URL scheme in translated link
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "question": "Click",
                        "link": "https://example.com",
                        "translations": {
                            "es": {
                                "link": "ftp://invalid.com",
                            },
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "schemes" in response.json()["detail"]

        # Test invalid mailto in translated link
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "question": "Contact",
                        "link": "mailto:test@example.com",
                        "translations": {
                            "es": {
                                "link": "mailto:invalid",
                            },
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "invalid mailto" in response.json()["detail"].lower()

    def test_choices_translation_on_non_choice_question_silently_removed(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What do you think?",
                        "translations": {
                            "es": {
                                "question": "¿Qué piensas?",
                                "choices": ["Option A", "Option B"],
                            },
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        translations = response.json()["questions"][0]["translations"]["es"]
        assert "choices" not in translations
        assert translations["question"] == "¿Qué piensas?"

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_creation_context_is_set_to_surveys(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response_data = response.json()

        # Ensure that a FeatureFlag has been created
        ff_instance = FeatureFlag.objects.get(id=response_data["internal_targeting_flag"]["id"])
        self.assertIsNotNone(ff_instance)

        # Verify that report_user_action was called for the feature flag creation
        mock_report_user_action.assert_any_call(
            ANY,
            "feature flag created",
            {
                "feature_flag_id": ff_instance.id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": True,
                "condition_rollout_percentages": [100],
                "has_filters": True,
                "filter_count": 2,
                "created_at": ff_instance.created_at,
                "aggregating_by_groups": False,
                "payload_count": 0,
                "creation_context": "surveys",
            },
            team=ANY,
            request=ANY,
        )

    def test_create_adds_user_interactivity_filters(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What do you think of the new notebooks feature?",
                    }
                ],
                "targeting_flag_filters": None,
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        survey = Survey.objects.get(id=response_data["id"])
        assert survey
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["description"] == "Get feedback on the new notebooks feature"
        assert response_data["type"] == "popover"
        assert response_data["schedule"] == "once"
        assert response_data["enable_partial_responses"] is False
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What do you think of the new notebooks feature?",
            }
        ]
        assert response_data["created_by"]["id"] == self.user.id
        assert survey.internal_targeting_flag
        survey_id = response_data["id"]
        user_submitted_dismissed_filter = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }

        assert survey.internal_targeting_flag is not None
        assert survey.internal_targeting_flag.filters == user_submitted_dismissed_filter
        assert survey.internal_targeting_flag.active is False

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )
        survey = Survey.objects.get(id=response_data["id"])
        assert survey.internal_targeting_flag is not None
        assert survey.internal_targeting_flag.active is True

    def test_adding_iterations_to_existing_survey_updates_internal_targeting_flag(self):
        # Step 1: Create a survey WITHOUT iterations
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey without iterations initially",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data

        survey = Survey.objects.get(id=response_data["id"])
        survey_id = str(survey.id)

        # Verify the internal_targeting_flag has properties WITHOUT iteration suffix
        expected_filters_without_iteration = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }
        assert survey.internal_targeting_flag is not None
        assert survey.internal_targeting_flag.filters == expected_filters_without_iteration

        # Step 2: Update the survey to ADD iterations
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 3,
                "iteration_frequency_days": 30,
            },
            format="json",
        )
        assert update_response.status_code == status.HTTP_200_OK, update_response.json()

        survey.refresh_from_db()

        # Verify current_iteration is set
        assert survey.current_iteration == 1

        # Step 3: Verify the internal_targeting_flag NOW has properties WITH iteration suffix
        expected_filters_with_iteration = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}/1",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}/1",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }

        assert survey.internal_targeting_flag is not None
        survey.internal_targeting_flag.refresh_from_db()
        assert survey.internal_targeting_flag.filters == expected_filters_with_iteration, (
            f"Expected iteration-aware filters but got: {survey.internal_targeting_flag.filters}"
        )

    def test_can_create_survey_with_linked_flag_and_targeting(self):
        notebooks_flag = FeatureFlag.objects.create(team=self.team, key="notebooks", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
                "linked_flag_id": notebooks_flag.id,
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["linked_flag"]["id"] == notebooks_flag.id
        assert FeatureFlag.objects.filter(id=response_data["targeting_flag"]["id"]).exists()
        self.assertNotEqual(response_data["targeting_flag"]["key"], "survey-targeting-power-users-survey")
        assert re.match(r"^survey-targeting-[a-z0-9]+$", response_data["targeting_flag"]["key"])
        assert response_data["schedule"] == "once"
        assert response_data["enable_partial_responses"] is False

        assert response_data["targeting_flag"]["filters"] == {
            "groups": [
                {
                    "variant": None,
                    "properties": [
                        {
                            "key": "billing_plan",
                            "value": ["cloud"],
                            "operator": "exact",
                            "type": "person",
                        }
                    ],
                    "rollout_percentage": None,
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }
        assert response_data["conditions"] == {"url": "https://app.posthog.com/notebooks"}
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What would you want to improve from notebooks?",
            }
        ]

    def test_can_create_survey_with_targeting_with_remove_parameter(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "remove_targeting_flag": False,
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert FeatureFlag.objects.filter(id=response_data["targeting_flag"]["id"]).exists()
        assert response_data["targeting_flag"]["filters"] == {
            "groups": [
                {
                    "variant": None,
                    "properties": [
                        {
                            "key": "billing_plan",
                            "value": ["cloud"],
                            "operator": "exact",
                            "type": "person",
                        }
                    ],
                    "rollout_percentage": None,
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }
        assert response_data["conditions"] == {"url": "https://app.posthog.com/notebooks"}
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What would you want to improve from notebooks?",
            }
        ]

    def test_used_in_survey_is_populated_correctly_for_feature_flag_list(self) -> None:
        ff_key = "notebooks"
        notebooks_flag = FeatureFlag.objects.create(team=self.team, key=ff_key, created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
                "linked_flag_id": notebooks_flag.id,
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["linked_flag"]["id"] == notebooks_flag.id
        assert FeatureFlag.objects.filter(id=response_data["targeting_flag"]["id"]).exists()

        created_survey1 = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks random survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
                "linked_flag_id": notebooks_flag.id,
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["linked_flag"]["id"] == notebooks_flag.id
        assert response_data["targeting_flag"] is None

        created_survey2 = response.json()["id"]

        # add another random feature flag
        self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": f"flag",
                "key": f"flag_0",
                "filters": {"groups": [{"rollout_percentage": 5}]},
            },
            format="json",
        ).json()

        # Includes one query for the project's replay gates
        with self.assertNumQueries(15):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            result = response.json()

            self.assertEqual(result["count"], 2)

            self.assertEqual(
                [(res["key"], sorted([survey["id"] for survey in res["surveys"]])) for res in result["results"]],
                [("flag_0", []), (ff_key, sorted([created_survey1, created_survey2]))],
            )

    def test_updating_survey_with_invalid_iteration_count_is_rejected(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                        }
                    ]
                },
                "iteration_count": MAX_ITERATION_COUNT + 1,
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        assert survey_with_targeting.status_code == status.HTTP_400_BAD_REQUEST
        assert survey_with_targeting.json() == {
            "type": "validation_error",
            "code": "max_value",
            "detail": f"Ensure this value is less than or equal to {MAX_ITERATION_COUNT}.",
            "attr": "iteration_count",
        }

    def test_updating_survey_with_invalid_targeting_throws_appropriate_error(self):
        cohort_not_valid_for_ff = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 2,
                            "time_interval": "week",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        },
                        {"key": "email", "value": "test@posthog.com", "type": "person"},
                    ],
                }
            },
            name="cohort2",
        )
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "id",
                                    "value": cohort_not_valid_for_ff.pk,
                                    "operator": "in",
                                    "type": "cohort",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )

        assert survey_with_targeting.status_code == status.HTTP_400_BAD_REQUEST
        assert survey_with_targeting.json() == {
            "type": "validation_error",
            "code": "behavioral_cohort_found",
            "detail": (
                "Cohort 'cohort2' has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in surveys. "
                "To show the survey after someone does an event, add an event trigger to the survey's display conditions. "
                "To keep this audience, duplicate the cohort as a static cohort and target that."
            ),
            "attr": None,
        }

    @parameterized.expand(
        [
            (
                "realtime_off",
                None,
                "Real-time is off for cohort 'Weekly visitors', so surveys can't target it. Open the cohort's page to "
                "turn real-time on, or to see why it can't be turned on.",
            ),
            (
                "realtime_not_ready",
                datetime(2026, 1, 1, tzinfo=UTC),
                "Cohort 'Weekly visitors' isn't ready for surveys yet. Preparing a cohort usually takes under 30 "
                "minutes. Open the cohort to see whether PostHog is still preparing it, and try again once it shows "
                "as real-time.",
            ),
        ]
    )
    def test_survey_targeting_a_realtime_cohort_that_can_become_targetable_is_refused_without_static_copy_advice(
        self, _name: str, realtime_enabled_at: datetime | None, expected_detail: str
    ):
        RealtimeCohortTeamAccess.objects.create(
            team=self.team,
            level=RealtimeCohortLevel.SERVING,
            purpose=RealtimeCohortAccessPurpose.BETA,
        )
        cohort = Cohort.objects.create(
            team=self.team,
            name="Weekly visitors",
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=realtime_enabled_at,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 1,
                            "time_interval": "week",
                            "value": "performed_event",
                            "type": "behavioral",
                        }
                    ],
                }
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey on a realtime cohort",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [{"properties": [{"key": "id", "value": cohort.pk, "operator": "in", "type": "cohort"}]}]
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "realtime_cohort_not_ready",
            "detail": expected_detail,
            "attr": None,
        }

    @parameterized.expand(
        [
            ("targeting_flag_filters", '{"groups": []}'),
            ("form_content", '{"type": "doc"}'),
        ]
    )
    def test_structured_param_as_json_string_returns_400_not_500(self, field, value):
        # Some MCP clients send a structured param as a JSON-encoded string when its
        # generated schema is empty. The server must name the bad field, not raise a 500.
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={"name": "survey with bad param", "type": "popover", field: value},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == field

    def test_updating_survey_with_targeting_creates_or_updates_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey_without_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
            },
            format="json",
        ).json()

        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).exists()
        assert survey_without_targeting["targeting_flag"] is None

        updated_survey_creates_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_without_targeting['id']}/",
            data={
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "email",
                                    "value": ["max@posthog.com"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        assert updated_survey_creates_targeting_flag.status_code == status.HTTP_200_OK
        assert updated_survey_creates_targeting_flag.json()["name"] == "survey without targeting"
        assert FeatureFlag.objects.filter(
            id=updated_survey_creates_targeting_flag.json()["targeting_flag"]["id"]
        ).exists()

        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().filters == {
            "groups": [
                {
                    "variant": None,
                    "properties": [
                        {
                            "key": "billing_plan",
                            "value": ["cloud"],
                            "operator": "exact",
                            "type": "person",
                        }
                    ],
                    "rollout_percentage": None,
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }
        updated_survey_updates_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "targeting_flag_filters": {"groups": [{"variant": None, "rollout_percentage": 20, "properties": []}]},
            },
        )
        assert updated_survey_updates_targeting_flag.status_code == status.HTTP_200_OK
        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().filters == {
            "groups": [
                {"variant": None, "properties": [], "rollout_percentage": 20, "aggregation_group_type_index": None}
            ],
            "aggregation_group_type_index": None,
        }

    def test_updating_survey_to_send_none_targeting_doesnt_delete_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        flagId = survey_with_targeting["targeting_flag"]["id"]
        assert FeatureFlag.objects.filter(id=flagId).exists()

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "name": "other",
                # "targeting_flag_filters": None, # don't delete these
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_200_OK
        assert updated_survey_deletes_targeting_flag.json()["name"] == "other"
        assert updated_survey_deletes_targeting_flag.json()["targeting_flag"] is not None

        assert FeatureFlag.objects.filter(id=flagId).exists()

    def test_updating_survey_to_remove_targeting_deletes_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        flagId = survey_with_targeting["targeting_flag"]["id"]
        assert FeatureFlag.objects.filter(id=flagId).exists()

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "remove_targeting_flag": True,  # delete targeting flag
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_200_OK
        assert updated_survey_deletes_targeting_flag.json()["name"] == "survey with targeting"
        assert updated_survey_deletes_targeting_flag.json()["targeting_flag"] is None

        with self.assertRaises(FeatureFlag.DoesNotExist):
            FeatureFlag.objects.get(id=flagId)

        with self.assertRaises(FeatureFlag.DoesNotExist):
            FeatureFlag.objects.get(key="survey-targeting-survey-with-targeting")

    def test_updating_survey_other_props_doesnt_delete_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        flagId = survey_with_targeting["targeting_flag"]["id"]
        assert FeatureFlag.objects.filter(id=flagId).exists()

        updated_survey_does_not_delete_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={"start_date": "2023-04-01T12:00:10"},
        )

        assert updated_survey_does_not_delete_targeting_flag.status_code == status.HTTP_200_OK
        assert updated_survey_does_not_delete_targeting_flag.json()["name"] == "survey with targeting"
        assert updated_survey_does_not_delete_targeting_flag.json()["targeting_flag"] is not None

        assert FeatureFlag.objects.filter(id=flagId).exists()

    def test_survey_targeting_flag_validation(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        flagId = survey_with_targeting["targeting_flag"]["id"]
        assert FeatureFlag.objects.filter(id=flagId).exists()

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [],
                        }
                    ]
                },
            },
        )

        invalid_detail = "Invalid operation: User targeting rolls out to everyone. If you want to roll out to everyone, delete this targeting"

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_400_BAD_REQUEST
        assert updated_survey_deletes_targeting_flag.json()["detail"] == invalid_detail

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": 100,
                            "properties": [{"key": "value"}],
                        },
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [],
                        },
                    ]
                },
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_400_BAD_REQUEST
        assert updated_survey_deletes_targeting_flag.json()["detail"] == invalid_detail

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": 100,
                            "properties": [{"key": "value"}],
                        },
                        {
                            "variant": None,
                            "rollout_percentage": 100,
                            "properties": [],
                        },
                    ]
                },
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_400_BAD_REQUEST
        assert updated_survey_deletes_targeting_flag.json()["detail"] == invalid_detail

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": 100,
                            "properties": [{"key": "value", "type": "person", "value": "bleh"}],
                        },
                        {
                            "variant": None,
                            "rollout_percentage": 30,
                            "properties": [],
                        },
                    ]
                },
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_200_OK

    @parameterized.expand([("regex",), ("not_regex",)])
    def test_survey_targeting_flag_rejects_invalid_regex(self, operator):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with bad regex",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "email",
                                    "value": "[unclosed",
                                    "operator": operator,
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "invalid regex pattern" in response.json()["detail"]

    def test_survey_targeting_flag_numeric_validation(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with numeric targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "$browser_version",
                                    "value": "10",
                                    "operator": "gt",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": ""},
            },
            format="json",
        )
        assert survey_with_targeting.status_code == status.HTTP_201_CREATED

    def test_updating_survey_to_send_none_linked_flag_removes_linking(self):
        linked_flag = FeatureFlag.objects.create(team=self.team, key="early-access", created_by=self.user)

        survey_with_linked_flag = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "linked_flag_id": linked_flag.id,
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        flagId = survey_with_linked_flag["linked_flag"]["id"]
        assert FeatureFlag.objects.filter(id=flagId).exists()

        updated_survey_removes_linked_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_linked_flag['id']}/",
            data={
                "linked_flag_id": None,
            },
        )

        assert updated_survey_removes_linked_flag.status_code == status.HTTP_200_OK
        assert updated_survey_removes_linked_flag.json()["name"] == "survey with targeting"
        assert updated_survey_removes_linked_flag.json()["linked_flag"] is None

        assert FeatureFlag.objects.filter(id=flagId).exists()

    def test_deleting_survey_does_not_delete_linked_flag(self):
        linked_flag = FeatureFlag.objects.create(team=self.team, key="early-access", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Early access survey",
                "type": "popover",
                "linked_flag_id": linked_flag.id,
            },
            format="json",
        )
        assert FeatureFlag.objects.filter(id=linked_flag.id).exists()

        deleted_survey = self.client.delete(
            f"/api/projects/{self.team.id}/surveys/{response.json()['id']}/",
            format="json",
        )
        assert deleted_survey.status_code == status.HTTP_204_NO_CONTENT
        assert FeatureFlag.objects.filter(id=linked_flag.id).exists()

    def test_creating_survey_with_linked_flag_from_different_team_returns_400(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_flag = FeatureFlag.objects.create(team=other_team, key="other-team-flag", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_flag_id": other_flag.id,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Feature Flag with this ID does not exist" in str(response.json())

    def test_updating_survey_with_linked_flag_from_different_team_returns_400(self):
        own_flag = FeatureFlag.objects.create(team=self.team, key="own-flag", created_by=self.user)
        survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_flag_id": own_flag.id,
            },
            format="json",
        ).json()

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_flag = FeatureFlag.objects.create(team=other_team, key="other-team-flag", created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey['id']}/",
            data={"linked_flag_id": other_flag.id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Feature Flag with this ID does not exist" in str(response.json())

    def test_creating_survey_with_targeting_flag_from_different_team_returns_400(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_flag = FeatureFlag.objects.create(team=other_team, key="other-team-flag", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "targeting_flag_id": other_flag.id,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Targeting Feature Flag with this ID does not exist" in str(response.json())
        assert FeatureFlag.objects.filter(id=other_flag.id).exists()

    def test_updating_survey_with_targeting_flag_from_different_team_returns_400(self):
        survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
            },
            format="json",
        ).json()

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_flag = FeatureFlag.objects.create(team=other_team, key="other-team-flag", created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey['id']}/",
            data={"targeting_flag_id": other_flag.id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Targeting Feature Flag with this ID does not exist" in str(response.json())
        assert FeatureFlag.objects.filter(id=other_flag.id).exists()

    def test_creating_survey_with_nonexistent_linked_flag_returns_400(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_flag_id": 999999,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Feature Flag with this ID does not exist" in str(response.json())

    def test_creating_survey_with_linked_insight_from_different_team_returns_400(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_insight = Insight.objects.create(team=other_team, name="other-team-insight", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_insight_id": other_insight.id,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Insight with this ID does not exist" in str(response.json())
        assert not Survey.objects.filter(linked_insight_id=other_insight.id).exists()

    def test_updating_survey_with_linked_insight_from_different_team_returns_400(self):
        own_insight = Insight.objects.create(team=self.team, name="own-insight", created_by=self.user)
        survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_insight_id": own_insight.id,
            },
            format="json",
        ).json()

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_insight = Insight.objects.create(team=other_team, name="other-team-insight", created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey['id']}/",
            data={"linked_insight_id": other_insight.id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Insight with this ID does not exist" in str(response.json())
        assert Survey.objects.get(id=survey["id"]).linked_insight_id == own_insight.id

    def test_creating_survey_with_nonexistent_linked_insight_returns_400(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_insight_id": 999999,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Insight with this ID does not exist" in str(response.json())

    def test_can_create_survey_with_linked_insight_in_same_team(self):
        own_insight = Insight.objects.create(team=self.team, name="own-insight", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Test Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "Test?"}],
                "linked_insight_id": own_insight.id,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert Survey.objects.get(id=response.json()["id"]).linked_insight_id == own_insight.id

    def test_deleting_survey_deletes_targeting_flag(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
            },
            format="json",
        )
        assert FeatureFlag.objects.filter(id=response.json()["targeting_flag"]["id"]).exists()

        deleted_survey = self.client.delete(
            f"/api/projects/{self.team.id}/surveys/{response.json()['id']}/",
            format="json",
        )
        assert deleted_survey.status_code == status.HTTP_204_NO_CONTENT
        assert not FeatureFlag.objects.filter(id=response.json()["targeting_flag"]["id"]).exists()

    def test_inactive_surveys_disables_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()
        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().active is False
        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )
        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().active is True
        # stop the survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "end_date": datetime.now() + timedelta(days=1),
            },
        )
        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().active is False
        # resume survey again
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "end_date": None,
            },
        )
        assert FeatureFlag.objects.filter(id=survey_with_targeting["targeting_flag"]["id"]).get().active is True

    def test_inactive_surveys_disables_internal_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        assert survey
        assert survey.internal_targeting_flag
        assert survey.internal_targeting_flag.active is False
        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )

        assert FeatureFlag.objects.filter(id=survey.internal_targeting_flag.id).get().active is True
        # stop the survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "end_date": datetime.now() + timedelta(days=1),
            },
        )

        assert FeatureFlag.objects.filter(id=survey.internal_targeting_flag.id).get().active is False

        # resume survey again
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "end_date": None,
            },
        )
        assert FeatureFlag.objects.filter(id=survey.internal_targeting_flag.id).get().active is True

    def test_archiving_stopped_survey_disables_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        targeting_flag_id = survey_with_targeting["targeting_flag"]["id"]
        assert survey.internal_targeting_flag is not None
        internal_flag_id = survey.internal_targeting_flag.id

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now() - timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

        # stop survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": datetime.now() + timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

        # archive the already-stopped survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"archived": True},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

    @parameterized.expand([("patch_start_date", False), ("launch_action", True)])
    def test_starting_a_survey_checks_the_runtime_of_its_targeting_flag_dependencies(self, _name, use_launch):
        survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {"key": "billing_plan", "value": ["cloud"], "operator": "exact", "type": "person"}
                            ],
                        }
                    ],
                },
            },
            format="json",
        ).json()
        targeting_flag = FeatureFlag.objects.get(id=survey["targeting_flag"]["id"])
        dependency = FeatureFlag.objects.create(
            team=self.team, key="client-only", evaluation_runtime="client", filters={"groups": []}
        )
        FeatureFlag.objects.filter(pk=targeting_flag.pk).update(
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": str(dependency.id),
                                "type": "flag",
                                "value": "true",
                                "operator": "flag_evaluates_to",
                            }
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
            evaluation_runtime="server",
        )

        if use_launch:
            response = self.client.post(f"/api/projects/{self.team.id}/surveys/{survey['id']}/launch/")
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/surveys/{survey['id']}/",
                data={"start_date": datetime.now() - timedelta(days=1)},
            )

        assert response.status_code == 400, response.json()
        assert "client-side only" in str(response.json())
        assert FeatureFlag.objects.get(pk=targeting_flag.pk).active is False
        assert Survey.objects.get(id=survey["id"]).start_date is None

    def test_unrelated_patch_to_stopped_survey_keeps_flags_inactive(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        targeting_flag_id = survey_with_targeting["targeting_flag"]["id"]
        assert survey.internal_targeting_flag is not None
        internal_flag_id = survey.internal_targeting_flag.id

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now() - timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

        # stop survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": datetime.now() + timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

        # unrelated update — just rename the survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"name": "renamed survey"},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

    def test_archiving_running_survey_disables_targeting_flag(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        targeting_flag_id = survey_with_targeting["targeting_flag"]["id"]
        assert survey.internal_targeting_flag is not None
        internal_flag_id = survey.internal_targeting_flag.id

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now() - timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

        # archive while still running (frontend sends end_date + archived together)
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "archived": True,
                "end_date": datetime.now().isoformat(),
            },
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

    def test_unarchiving_stopped_survey_keeps_flags_inactive(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        targeting_flag_id = survey_with_targeting["targeting_flag"]["id"]
        assert survey.internal_targeting_flag is not None
        internal_flag_id = survey.internal_targeting_flag.id

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now() - timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

        # stop survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": datetime.now() + timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

        # archive the stopped survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"archived": True},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

        # unarchive the survey — flags stay inactive because the survey
        # is still stopped (end_date is set)
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"archived": False},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

    def test_resuming_stopped_survey_reactivates_both_flags(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        survey = Survey.objects.get(id=survey_with_targeting["id"])
        targeting_flag_id = survey_with_targeting["targeting_flag"]["id"]
        assert survey.internal_targeting_flag is not None
        internal_flag_id = survey.internal_targeting_flag.id

        # launch survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now() - timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

        # stop survey
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": datetime.now() + timedelta(days=1)},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is False
        assert FeatureFlag.objects.get(id=internal_flag_id).active is False

        # resume survey by clearing end_date
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": None},
        )
        assert FeatureFlag.objects.get(id=targeting_flag_id).active is True
        assert FeatureFlag.objects.get(id=internal_flag_id).active is True

    def test_survey_with_wait_period_creates_targeting_flag_with_last_seen_date_check(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with wait period",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "conditions": {
                    "seenSurveyWaitPeriodInDays": 7,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data

        survey = Survey.objects.get(id=response_data["id"])
        survey_id = str(survey.id)
        assert survey.internal_targeting_flag is not None

        expected_filters = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": "$survey_last_seen_date",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                },
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": "$survey_last_seen_date",
                            "type": "person",
                            "value": "7d",
                            "operator": "is_date_before",
                        },
                    ],
                    "aggregation_group_type_index": None,
                },
            ],
            "aggregation_group_type_index": None,
        }
        assert survey.internal_targeting_flag is not None
        assert survey.internal_targeting_flag.filters == expected_filters

    def test_survey_without_wait_period_has_single_group_targeting_flag(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey without wait period",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "conditions": {
                    "url": "https://example.com",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data

        survey = Survey.objects.get(id=response_data["id"])
        survey_id = str(survey.id)
        assert survey.internal_targeting_flag is not None

        expected_filters = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }
        assert survey.internal_targeting_flag.filters == expected_filters

    def test_updating_survey_wait_period_updates_targeting_flag(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey to update",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data

        survey = Survey.objects.get(id=response_data["id"])
        assert survey.internal_targeting_flag is not None
        assert len(survey.internal_targeting_flag.filters["groups"]) == 1

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "conditions": {
                    "seenSurveyWaitPeriodInDays": 14,
                },
            },
            format="json",
        )
        assert update_response.status_code == status.HTTP_200_OK

        survey.refresh_from_db()
        assert survey.internal_targeting_flag is not None
        survey.internal_targeting_flag.refresh_from_db()
        assert len(survey.internal_targeting_flag.filters["groups"]) == 2

        second_group = survey.internal_targeting_flag.filters["groups"][1]
        last_seen_property = next((p for p in second_group["properties"] if p["key"] == "$survey_last_seen_date"), None)
        assert last_seen_property is not None
        assert last_seen_property["value"] == "14d"
        assert last_seen_property["operator"] == "is_date_before"

    @parameterized.expand(
        [
            ("text", "7"),
            # A JSON integer has no width limit, and this one is wider than a float.
            ("oversized_number", -(10**309)),
        ]
    )
    def test_survey_rejects_a_wait_period_that_is_not_a_number(self, _name: str, wait_period_days: object):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with a bad wait period",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "conditions": {
                    "seenSurveyWaitPeriodInDays": wait_period_days,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "seenSurveyWaitPeriodInDays" in response_data["detail"]
        assert not Survey.objects.filter(name="Survey with a bad wait period").exists()

    def test_can_list_surveys(self):
        self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "description": "Make notebooks better",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
            },
        )

        list = self.client.get(f"/api/projects/{self.team.id}/surveys/")
        response_data = list.json()
        assert list.status_code == status.HTTP_200_OK, response_data
        survey = Survey.objects.get(team_id=self.team.id)
        assert response_data == {
            "count": 1,
            "next": None,
            "previous": None,
            "results": [
                {
                    "id": ANY,
                    "name": "Notebooks power users survey",
                    "description": "Make notebooks better",
                    "type": "popover",
                    "schedule": "once",
                    "enable_iframe_embedding": False,
                    "enable_partial_responses": False,
                    "questions": [
                        {
                            "id": response_data["results"][0]["questions"][0]["id"],
                            "type": "open",
                            "question": "What would you want to improve from notebooks?",
                        }
                    ],
                    "appearance": {
                        "displayThankYouMessage": True,
                        "thankYouMessageHeader": "Thank you for your feedback!",
                    },
                    "created_at": ANY,
                    "created_by": ANY,
                    "targeting_flag": None,
                    "base_language": "en",
                    "translations": None,
                    "internal_targeting_flag": {
                        "id": ANY,
                        "team_id": self.team.id,
                        "key": ANY,
                        "name": "Targeting flag for survey Notebooks power users survey",
                        "filters": {
                            "groups": [
                                {
                                    "variant": "",
                                    "properties": [
                                        {
                                            "key": f"$survey_dismissed/{survey.id}",
                                            "type": "person",
                                            "value": "is_not_set",
                                            "operator": "is_not_set",
                                        },
                                        {
                                            "key": f"$survey_responded/{survey.id}",
                                            "type": "person",
                                            "value": "is_not_set",
                                            "operator": "is_not_set",
                                        },
                                    ],
                                    "rollout_percentage": 100,
                                    "aggregation_group_type_index": None,
                                }
                            ],
                            "aggregation_group_type_index": None,
                        },
                        "deleted": False,
                        "active": False,
                        "ensure_experience_continuity": False,
                        "version": ANY,  # Add version field with ANY matcher
                        "evaluation_runtime": "all",
                        "evaluation_contexts": [],
                        "bucketing_identifier": "distinct_id",
                    },
                    "linked_flag": None,
                    "linked_flag_id": None,
                    "linked_insight_id": None,
                    "conditions": None,
                    "archived": False,
                    "start_date": None,
                    "end_date": None,
                    "responses_limit": None,
                    "feature_flag_keys": [
                        {"key": "linked_flag_key", "value": None},
                        {"key": "targeting_flag_key", "value": None},
                        {
                            "key": "internal_targeting_flag_key",
                            "value": survey.internal_targeting_flag.key if survey.internal_targeting_flag else None,
                        },
                        {"key": "internal_response_sampling_flag_key", "value": None},
                    ],
                    "iteration_count": None,
                    "iteration_frequency_days": None,
                    "repeat_until_stopped": False,
                    "iteration_start_dates": [],
                    "current_iteration": None,
                    "current_iteration_start_date": None,
                    "response_sampling_start_date": None,
                    "response_sampling_interval_type": "week",
                    "response_sampling_interval": None,
                    "response_sampling_limit": None,
                    "response_sampling_daily_limits": None,
                    "form_content": None,
                    "user_access_level": "manager",
                }
            ],
        }

    def test_list_surveys_excludes_product_tour_linked_surveys(self):
        regular_survey = Survey.objects.create(
            team=self.team,
            name="Regular survey",
            type="popover",
            questions=[{"type": "open", "question": "How are you?"}],
        )

        product_tour_survey = Survey.objects.create(
            team=self.team,
            name="Product tour survey",
            type="api",
            questions=[{"type": "rating", "question": "Rate this step"}],
        )
        product_tour = ProductTour.objects.create(
            team=self.team,
            name="Test Tour",
            content={"steps": []},
        )
        product_tour.linked_surveys.add(product_tour_survey)

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] == str(regular_survey.id)
        assert existing_survey_ids([regular_survey.id, product_tour_survey.id], team_id=self.team.id) == {
            regular_survey.id
        }

    def test_updating_survey_name_validates(self):
        survey_with_targeting = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with targeting",
                "type": "popover",
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        ).json()

        self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
            },
            format="json",
        ).json()

        self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={"name": "survey without targeting (2)", "type": "popover"},
            format="json",
        )

        updated_survey_deletes_targeting_flag = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_targeting['id']}/",
            data={
                "name": "survey without targeting",
            },
        )

        assert updated_survey_deletes_targeting_flag.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            updated_survey_deletes_targeting_flag.json()["detail"]
            == 'There is already another survey with this name. Use a different name, such as "survey without targeting (3)".'
        )

    @time_machine.travel("2023-05-01 12:00:00", tick=False)
    def test_update_survey_targeting_flag_filters_records_activity(self):
        linked_flag = FeatureFlag.objects.create(team=self.team, key="linked-flag", created_by=self.user)
        targeting_flag = FeatureFlag.objects.create(team=self.team, key="targeting-flag", created_by=self.user)
        internal_targeting_flag = FeatureFlag.objects.create(
            team=self.team, key="custom-targeting-flag", created_by=self.user
        )

        survey_with_flags = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Survey 2",
            type="popover",
            linked_flag=linked_flag,
            targeting_flag=targeting_flag,
            internal_targeting_flag=internal_targeting_flag,
            questions=[{"type": "open", "question": "What's a hedgehog?"}],
        )

        new_filters: dict[str, Any] = {
            "targeting_flag_filters": {
                "groups": [
                    {"variant": None, "properties": [], "rollout_percentage": 69},
                    {"variant": None, "properties": [], "rollout_percentage": 75},
                ],
                "payloads": {},
                "multivariate": None,
            }
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_flags.id}/",
            data={"targeting_flag_filters": new_filters},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_activity_log = [
            {
                "user": {"first_name": self.user.first_name, "email": self.user.email},
                "activity": "updated",
                "scope": "Survey",
                "item_id": str(survey_with_flags.id),
                "detail": {
                    "changes": [
                        {
                            "type": "Survey",
                            "action": "changed",
                            "field": "targeting_flag_filters",
                            "before": {"groups": []},
                            "after": new_filters,
                        },
                    ],
                    "trigger": None,
                    "name": "Survey 2",
                    "short_id": None,
                    "type": None,
                },
                "created_at": "2023-05-01T12:00:00Z",
            }
        ]

        self._assert_survey_activity(expected_activity_log)

    @time_machine.travel("2023-05-01 12:00:00", tick=False)
    def test_create_survey_records_activity(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "New Survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "What's your favorite feature?"}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        survey_id = response.json()["id"]

        self._assert_survey_activity(
            [
                {
                    "user": {"first_name": self.user.first_name, "email": self.user.email},
                    "activity": "created",
                    "scope": "Survey",
                    "item_id": survey_id,
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": "New Survey",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": "2023-05-01T12:00:00Z",
                }
            ],
        )

    @time_machine.travel("2023-05-01 12:00:00", tick=False)
    def test_update_survey_records_activity(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Original Survey",
            type="popover",
            questions=[{"type": "open", "question": "Initial question?"}],
        )
        assert survey.questions is not None

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "name": "Updated Survey",
                "questions": [{"type": "open", "question": "Updated question?", "id": str(survey.questions[0]["id"])}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self._assert_survey_activity(
            [
                {
                    "user": {"first_name": self.user.first_name, "email": self.user.email},
                    "activity": "updated",
                    "scope": "Survey",
                    "item_id": str(survey.id),
                    "detail": {
                        "changes": [
                            {
                                "type": "Survey",
                                "action": "changed",
                                "field": "name",
                                "before": "Original Survey",
                                "after": "Updated Survey",
                            },
                            {
                                "type": "Survey",
                                "action": "changed",
                                "field": "questions",
                                "before": [
                                    {
                                        "id": str(survey.questions[0]["id"]),
                                        "type": "open",
                                        "question": "Initial question?",
                                    }
                                ],
                                "after": [
                                    {
                                        "id": str(survey.questions[0]["id"]),
                                        "type": "open",
                                        "question": "Updated question?",
                                    }
                                ],
                            },
                        ],
                        "trigger": None,
                        "name": "Updated Survey",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": "2023-05-01T12:00:00Z",
                }
            ],
        )

    @patch("products.surveys.backend.api.survey.report_user_action")
    @time_machine.travel("2023-05-01 12:00:00", tick=False)
    def test_update_survey_dates_calls_report_user_action(self, mock_report_user_action):
        survey = Survey.objects.create(
            team=self.team,
            name="Date Test Survey",
            type="popover",
            questions=[{"type": "open", "question": "Test question?"}],
        )

        start_date = datetime(2023, 5, 2, tzinfo=UTC)
        end_date = datetime(2023, 5, 10, tzinfo=UTC)

        # set the start date / aka launch survey
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": start_date},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_properties = {
            "name": "Date Test Survey",
            "id": survey.id,
            "survey_type": "popover",
            "question_types": ["open"],
            "created_at": survey.created_at,
        }

        mock_report_user_action.assert_called_once_with(
            self.user,
            "survey launched",
            {
                **expected_properties,
                "start_date": start_date,
                "end_date": None,
            },
            team=self.team,
            request=ANY,
        )
        mock_report_user_action.reset_mock()

        # set the end date / aka stop survey
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": end_date},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_report_user_action.assert_called_once_with(
            self.user,
            "survey stopped",
            {
                **expected_properties,
                "start_date": start_date,
                "end_date": end_date,
            },
            team=self.team,
            request=ANY,
        )
        mock_report_user_action.reset_mock()

        # remove the end date / aka resume survey
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"end_date": None},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        mock_report_user_action.assert_called_once_with(
            self.user,
            "survey resumed",
            {
                **expected_properties,
                "start_date": start_date,
                "end_date": None,
            },
            team=self.team,
            request=ANY,
        )

    @time_machine.travel("2023-05-01 12:00:00", tick=False)
    def test_delete_survey_records_activity(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Survey to Delete",
            type="popover",
            questions=[{"type": "open", "question": "Question?"}],
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/surveys/{survey.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self._assert_survey_activity(
            [
                {
                    "user": {"first_name": self.user.first_name, "email": self.user.email},
                    "activity": "deleted",
                    "scope": "Survey",
                    "item_id": str(survey.id),
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": "Survey to Delete",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": "2023-05-01T12:00:00Z",
                }
            ],
        )

    def _assert_survey_activity(self, expected):
        activity = self.client.get(f"/api/projects/{self.team.id}/surveys/activity").json()
        results = activity["results"]
        for item in results:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)
        self.assertEqual(results, expected)

    def test_validate_schedule_on_create(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey with invalid schedule",
                "type": "popover",
                "schedule": "invalid_value",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Schedule must be one of: once, recurring, always"

    def test_validate_schedule_on_update(self):
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="survey to update",
            type="popover",
            questions=[{"type": "open", "question": "Why's a hedgehog?"}],
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "schedule": "invalid_value",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Schedule must be one of: once, recurring, always"

    def test_questions_get_ids_when_creating_survey(self):
        """Test that questions get IDs assigned when creating a survey through the API."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Question ID Test Survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What do you think of this feature?",
                    },
                    {
                        "type": "rating",
                        "question": "How would you rate this feature?",
                        "scale": 5,
                    },
                ],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response_data = response.json()

        # Check that all questions have IDs
        for question in response_data["questions"]:
            self.assertIn("id", question)
            self.assertIsNotNone(question["id"])
            self.assertTrue(len(question["id"]) > 0)

    def test_question_ids_preserved_when_updating_survey(self):
        """Test that question IDs are preserved when updating a survey through the API."""
        # First create a survey
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Question ID Update Test",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "Original question 1",
                    },
                    {
                        "type": "rating",
                        "question": "Original question 2",
                        "scale": 5,
                    },
                ],
            },
            format="json",
        )

        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        survey_data = create_response.json()
        survey_id = survey_data["id"]

        # Get the assigned question IDs
        original_question_ids = [q["id"] for q in survey_data["questions"]]

        # Update the survey with modified questions, keeping the first question's ID
        # and adding a new question without an ID
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={
                "questions": [
                    {
                        "type": "open",
                        "question": "Updated question 1",
                        "id": original_question_ids[0],  # Keep the original ID
                    },
                    {
                        "type": "open",
                        "question": "New question without ID",
                        # No ID provided, should get a new one
                    },
                ],
            },
            format="json",
        )

        self.assertEqual(update_response.status_code, status.HTTP_200_OK)
        updated_data = update_response.json()

        # Check that we have 2 questions
        self.assertEqual(len(updated_data["questions"]), 2)

        # First question should keep its ID
        self.assertEqual(updated_data["questions"][0]["id"], original_question_ids[0])

        # Second question should have a new ID
        self.assertIn("id", updated_data["questions"][1])
        self.assertIsNotNone(updated_data["questions"][1]["id"])
        self.assertNotIn(updated_data["questions"][1]["id"], original_question_ids)

    @parameterized.expand(
        [
            # Each payload item is (index of the stored question it edits or None for a new one, overrides, send its id).
            # Expected is, per returned question, the index of the stored question whose id it must carry, or None for a fresh id.
            (
                "no_ids_one_field_changed",
                [(0, {}, False), (1, {"hasOpenChoice": True}, False), (2, {}, False)],
                [0, 1, 2],
            ),
            (
                "no_ids_reworded_is_indistinguishable_from_replaced",
                [(0, {"question": "Reworded?"}, False), (1, {}, False), (2, {}, False)],
                [None, 1, 2],
            ),
            ("no_ids_reordered", [(2, {}, False), (0, {}, False), (1, {}, False)], [2, 0, 1]),
            ("no_ids_first_removed", [(1, {}, False), (2, {}, False)], [1, 2]),
            (
                "no_ids_question_added",
                [(0, {}, False), (1, {}, False), (2, {}, False), (None, {"question": "Anything else?"}, False)],
                [0, 1, 2, None],
            ),
            ("no_ids_type_changed", [(0, {"type": "rating", "scale": 5}, False), (1, {}, False)], [None, 1]),
            ("ids_reordered", [(2, {}, True), (1, {}, True), (0, {}, True)], [2, 1, 0]),
            (
                "ids_with_new_question_in_removed_slot",
                [
                    (0, {}, True),
                    (None, {"type": "single_choice", "question": "Which add-on?", "choices": ["None", "Some"]}, False),
                    (2, {}, True),
                ],
                [0, None, 2],
            ),
            (
                "ids_with_removed_question_readded_without_id",
                [(0, {}, True), (1, {}, False), (2, {}, True)],
                [0, 1, 2],
            ),
            (
                "no_ids_twin_stored_questions_are_ambiguous",
                [(3, {}, False), (1, {}, True), (2, {}, True)],
                [None, 1, 2],
                [{"type": "open", "question": "What brought you here?", "description": "Second copy"}],
            ),
            (
                "no_ids_twin_sent_questions_are_ambiguous",
                [(0, {}, False), (0, {"description": "Copy"}, False), (1, {}, True), (2, {}, True)],
                [None, None, 1, 2],
            ),
        ]
    )
    def test_question_ids_survive_questions_patch(self, _name, payload_spec, expected_sources, extra_stored=()):
        stored: list[dict[str, Any]] = [
            {"id": str(uuid.uuid4()), "type": "open", "question": "What brought you here?"},
            {"id": str(uuid.uuid4()), "type": "single_choice", "question": "Which plan?", "choices": ["Free", "Paid"]},
            {"id": str(uuid.uuid4()), "type": "rating", "question": "How likely to recommend?", "scale": 10},
            *({"id": str(uuid.uuid4()), **extra} for extra in extra_stored),
        ]
        survey = Survey.objects.create(
            team=self.team, created_by=self.user, name="live survey", type="popover", questions=stored
        )

        questions = []
        for source, overrides, send_id in payload_spec:
            base = stored[source] if source is not None else {"type": "open"}
            question = {**base, **overrides}
            if not send_id:
                question.pop("id", None)
            questions.append(question)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/", data={"questions": questions}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        returned_ids = [q["id"] for q in response.json()["questions"]]
        stored_ids = {q["id"] for q in stored}
        for returned_id, source in zip(returned_ids, expected_sources, strict=True):
            if source is None:
                assert returned_id and returned_id not in stored_ids
            else:
                assert returned_id == stored[source]["id"]
        assert len(set(returned_ids)) == len(returned_ids)

    def test_custom_question_ids_accepted_when_creating_survey(self):
        """Test that custom question IDs are accepted when creating a survey."""
        custom_id_1 = "custom-id-1"
        custom_id_2 = "custom-id-2"

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Custom Question ID Test",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "Question with custom ID 1",
                        "id": custom_id_1,
                    },
                    {
                        "type": "open",
                        "question": "Question with custom ID 2",
                        "id": custom_id_2,
                    },
                ],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response_data = response.json()

        # Check that the custom IDs were preserved
        self.assertEqual(response_data["questions"][0]["id"], custom_id_1)
        self.assertEqual(response_data["questions"][1]["id"], custom_id_2)

    def test_search_survey_by_name(self):
        self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "NPS Survey 2024",
                "description": "Annual NPS survey",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
            },
            format="json",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=NPS")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["name"], "NPS Survey 2024")

    def test_search_survey_by_description(self):
        self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Product Feedback Survey",
                "description": "product feedback collection",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
            },
            format="json",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=product")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["name"], "Product Feedback Survey")

    def test_search_survey_with_no_results(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=nonexistent")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 0)

    def test_search_survey_with_pagination(self):
        for i in range(15):
            self.client.post(
                f"/api/projects/{self.team.id}/surveys/",
                data={
                    "name": f"Product Survey {i}",
                    "description": f"Product feedback {i}",
                    "type": "popover",
                    "questions": [{"type": "open", "question": "What do you think?"}],
                    "targeting_flag_filters": None,
                },
                format="json",
            )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=Product&limit=10")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 10)  # Should return only 10 results
        self.assertTrue(data["next"] is not None)  # Should have next page
        self.assertTrue(data["count"] > 10)  # Total count should be more than 10

    def test_create_survey_in_specific_folder(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            {
                "name": "Survey with custom folder",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you like to see improved?",
                    }
                ],
                "_create_in_folder": "Special Folder/Surveys",
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        survey_id = response.json()["id"]
        assert survey_id is not None

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(team=self.team, ref=str(survey_id), type="survey").first()
        assert fs_entry is not None, "A FileSystem entry was not created for this Survey."
        assert "Special Folder/Surveys" in fs_entry.path, (
            f"Expected path to include 'Special Folder/Surveys', got '{fs_entry.path}'."
        )

    def test_survey_activity_respects_access_control(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        user2 = self._create_user("test2@posthog.com", level=OrganizationMembership.Level.MEMBER)

        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="secret survey",
        )
        AccessControl.objects.create(resource="survey", resource_id=survey.id, team=self.team, access_level="none")

        self.client.force_login(user2)

        retrieve_response = self.client.get(f"/api/projects/{self.team.pk}/surveys/{survey.id}/")
        self.assertEqual(retrieve_response.status_code, status.HTTP_403_FORBIDDEN)

        activity_response = self.client.get(f"/api/projects/{self.team.pk}/surveys/{survey.id}/activity/")
        self.assertEqual(activity_response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand(
        [
            (
                "exact match wins over partial matches",
                ["Ad Sales", "Email Sales", "Sales", "Sales Funnel", "Weekly Sales", "Unrelated"],
                "Sales",
                "Sales",
                ["Unrelated"],
            ),
            (
                "typo / transposition still matches via trigram",
                ["Customer feedback", "Unrelated"],
                "feeback",
                "Customer feedback",
                ["Unrelated"],
            ),
            (
                "prefix-as-you-type",
                ["Marketing survey", "Engineering survey"],
                "Marke",
                "Marketing survey",
                ["Engineering survey"],
            ),
            (
                "case-insensitive: lower",
                ["NPS Survey", "Engineering survey"],
                "nps",
                "NPS Survey",
                ["Engineering survey"],
            ),
            (
                "case-insensitive: upper",
                ["NPS Survey", "Engineering survey"],
                "NPS",
                "NPS Survey",
                ["Engineering survey"],
            ),
        ]
    )
    def test_list_filter_by_search_relevance(self, _name, survey_names, search, expected_first, excluded):
        for name in survey_names:
            Survey.objects.create(team=self.team, name=name, type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        result_names = [r["name"] for r in response.json()["results"]]

        assert result_names, f"expected at least one match for {search!r}, got nothing"
        assert result_names[0] == expected_first, f"expected {expected_first!r} first, got {result_names}"
        for name in excluded:
            assert name not in result_names, f"expected {name!r} excluded, got {result_names}"

    def test_list_filter_by_search_matches_description_with_lower_rank_than_name(self):
        name_match = Survey.objects.create(team=self.team, name="revenue", type="popover", questions=[])
        description_match = Survey.objects.create(
            team=self.team,
            name="Q4 review",
            description="Quarterly revenue survey",
            type="popover",
            questions=[],
        )
        Survey.objects.create(team=self.team, name="Unrelated", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=revenue")
        assert response.status_code == status.HTTP_200_OK
        result_ids = [r["id"] for r in response.json()["results"]]

        assert result_ids[:2] == [str(name_match.id), str(description_match.id)]
        assert all(r["name"] != "Unrelated" for r in response.json()["results"])

    @parameterized.expand(
        [
            ("whitespace-only", "   "),
            ("empty", ""),
        ]
    )
    def test_list_filter_by_search_blank_returns_all(self, _name, search):
        a = Survey.objects.create(team=self.team, name="Alpha", type="popover", questions=[])
        b = Survey.objects.create(team=self.team, name="Beta", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        result_ids = {r["id"] for r in response.json()["results"]}

        assert {str(a.id), str(b.id)}.issubset(result_ids)

    @parameterized.expand(
        [
            ("plain symbols", "&|!"),
            ("sql-injection-shaped", "'; DROP TABLE--"),
        ]
    )
    def test_list_filter_by_search_pathological_input_does_not_500(self, _name, search):
        Survey.objects.create(team=self.team, name="Survey overview", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": search})
        assert response.status_code == status.HTTP_200_OK

    def test_list_filter_by_search_nul_bytes_do_not_500(self):
        Survey.objects.create(team=self.team, name="Alpha", type="popover", questions=[])
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": "\x00\x00\x00"})
        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("at cap (200)", 200, status.HTTP_200_OK),
            ("just over cap (201)", 201, status.HTTP_400_BAD_REQUEST),
            ("very long (10k)", 10_000, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_list_filter_by_search_enforces_length_cap(self, _name, length, expected_status):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": "a" * length})
        assert response.status_code == expected_status

        if expected_status == status.HTTP_400_BAD_REQUEST:
            body = response.json()
            assert body["attr"] == "search", f"expected error scoped to 'search', got {body}"
            assert "200 characters" in body["detail"], f"expected error detail to mention the cap, got {body['detail']}"

    @parameterized.expand(
        [
            ("email in name", "alerts+ops@example.com", "alerts+ops@example.com"),
            ("uuid in name", "run 1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"),
            ("dotted identifier", "com.acme.billing survey", "com.acme.billing"),
        ]
    )
    def test_list_filter_by_search_matches_literal_substring_below_trigram_threshold(self, _name, survey_name, search):
        matching = Survey.objects.create(team=self.team, name=survey_name, type="popover", questions=[])
        Survey.objects.create(team=self.team, name="Totally unrelated", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        match_type_by_id = {r["id"]: r["search_match_type"] for r in results}
        assert match_type_by_id.get(str(matching.id)) == "exact", (
            "a literal substring must match and be labelled exact even when it scores below the trigram thresholds"
        )
        assert all(r["name"] != "Totally unrelated" for r in results)

    def test_list_filter_by_search_hides_similar_matches_when_exact_matches_exist(self):
        for name in ("feedback survey", "survey feedback", "feeback form", "Engineering survey"):
            Survey.objects.create(team=self.team, name=name, type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?search=feedback")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        match_type_by_name = {r["name"]: r["search_match_type"] for r in results}
        assert match_type_by_name == {
            "feedback survey": "exact",
            "survey feedback": "exact",
        }, "similar matches must be hidden when exact matches exist"

    def test_list_filter_by_search_match_type_absent_without_search(self):
        Survey.objects.create(team=self.team, name="Alpha", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        assert results
        assert all("search_match_type" not in r for r in results)


class TestMultipleChoiceQuestions(APIBaseTest):
    def test_create_survey_has_open_choice(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "multiple_choice",
                        "choices": ["Tutorials", "Customer case studies", "Product announcements", "Other"],
                        "question": "What can we do to improve our product?",
                        "buttonText": "Submit",
                        "description": "",
                        "hasOpenChoice": True,
                    }
                ],
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "<b>We'll use it to make notebooks better.<script>alert(0)</script>",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["questions"][0]["hasOpenChoice"] is True

    def test_create_survey_with_shuffle_options(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "multiple_choice",
                        "choices": ["Tutorials", "Customer case studies", "Product announcements", "Other"],
                        "question": "What can we do to improve our product?",
                        "buttonText": "Submit",
                        "description": "",
                        "hasOpenChoice": True,
                        "shuffleOptions": True,
                    }
                ],
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "<b>We'll use it to make notebooks better.<script>alert(0)</script>",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["questions"][0]["hasOpenChoice"] is True
        assert response_data["questions"][0]["shuffleOptions"] is True


class TestSurveyQuestionValidation(APIBaseTest):
    def test_create_basic_survey_question_validation(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What up?",
                        "description": "<script>alert(0)</script>check?",
                    },
                    {
                        "type": "link",
                        "link": "https://bazinga.com",
                        "question": "<b>What</b> do you think of the new notebooks feature?",
                    },
                ],
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "<b>We'll use it to make notebooks better.<script>alert(0)</script>",
                    "shuffleQuestions": True,
                    "surveyPopupDelaySeconds": 60,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["description"] == "Get feedback on the new notebooks feature"
        assert response_data["type"] == "popover"
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What up?",
                "description": "check?",
            },
            {
                "id": str(response_data["questions"][1]["id"]),
                "type": "link",
                "link": "https://bazinga.com",
                "question": "<b>What</b> do you think of the new notebooks feature?",
            },
        ]
        assert response_data["appearance"] == {
            "displayThankYouMessage": True,
            "thankYouMessageHeader": "Thanks for your feedback!",
            "thankYouMessageDescription": "<b>We'll use it to make notebooks better.</b>",
            "shuffleQuestions": True,
            "surveyPopupDelaySeconds": 60,
        }
        assert response_data["created_by"]["id"] == self.user.id

    def test_update_basic_survey_question_validation(self):
        basic_survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
            },
            format="json",
        ).json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{basic_survey['id']}/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What up?",
                        "description": "<script>alert(0)</script>check?",
                    },
                    {
                        "type": "link",
                        "link": "https://bazinga.com",
                        "question": "<b>What</b> do you think of the new notebooks feature?",
                    },
                ],
                "appearance": {
                    "thankYouMessageDescription": "<b>We'll use it to make notebooks better.<script>alert(0)</script>",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_200_OK, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["description"] == "Get feedback on the new notebooks feature"
        assert response_data["type"] == "popover"
        assert response_data["questions"] == [
            {
                "id": str(response_data["questions"][0]["id"]),
                "type": "open",
                "question": "What up?",
                "description": "check?",
            },
            {
                "id": str(response_data["questions"][1]["id"]),
                "type": "link",
                "link": "https://bazinga.com",
                "question": "<b>What</b> do you think of the new notebooks feature?",
            },
        ]
        assert response_data["appearance"] == {
            "thankYouMessageDescription": "<b>We'll use it to make notebooks better.</b>",
        }
        assert response_data["created_by"]["id"] == self.user.id

    def test_create_validate_link_url_scheme(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "link": "javascript:alert(1)",
                        "question": "<b>What</b> do you think of the new notebooks feature?",
                    },
                ],
            },
            format="json",
        )

        invalid_url = "Link must be a URL with one of these schemes: [https, mailto]"

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == invalid_url

    def test_create_validate_link_mailto(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "link": "mailto:#@%^%#$@#$@#.com",
                        "question": "<b>What</b> do you think of the new notebooks feature?",
                    },
                ],
            },
            format="json",
        )

        invalid_url = "Invalid mailto link. Please enter a valid mailto link (e.g., mailto:example@domain.com)."

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == invalid_url

    def test_update_validate_link_https_url(self):
        basic_survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "survey without targeting",
                "type": "popover",
            },
            format="json",
        ).json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{basic_survey['id']}/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "link",
                        "link": "https://#.com",
                        "question": "<b>What</b> do you think of the new notebooks feature?",
                    },
                ],
            },
            format="json",
        )
        invalid_url = "Invalid HTTPS URL. Please enter a valid HTTPS link."

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == invalid_url

    def test_cleaning_empty_questions(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [],
                "appearance": {
                    "thankYouMessageHeader": " ",
                    "thankYouMessageDescription": "",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["name"] == "Notebooks beta release survey"
        assert response_data["questions"] == []
        assert response_data["appearance"] == {
            "displayThankYouMessage": True,
            "thankYouMessageHeader": " ",
            "thankYouMessageDescription": "",
        }

    def test_validate_thank_you_with_invalid_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "appearance": "invalid",
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Appearance must be an object"

    def test_validate_question_with_missing_text(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [{"type": "open"}],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Question text is required"

    def test_validate_malformed_questions(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": "",
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Questions must be a list of objects"

    def test_validate_malformed_questions_as_string(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": "this is my question",
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Questions must be a list of objects"

    def test_validate_malformed_questions_as_array_of_strings(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": ["this is my question"],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Questions must be a list of objects"

    def test_validate_malformed_question_choices_as_string(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "question": "this is my question",
                        "type": "multiple_choice",
                        "choices": "these are my question choices",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Question choices must be a list of strings"

    def test_validate_malformed_question_choices_as_array_of_empty_strings(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "question": "this is my question",
                        "type": "multiple_choice",
                        "choices": ["", ""],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Question choices cannot be empty"

    def test_validate_shuffling_with_branching_on_create(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with shuffling and branching",
                "type": "popover",
                "appearance": {
                    "shuffleQuestions": True,
                },
                "questions": [
                    {
                        "type": "rating",
                        "question": "How likely are you to recommend us?",
                        "scale": 10,
                        "branching": {
                            "type": "response_based",
                            "responseValues": {
                                "promoters": "end",
                                "passives": "end",
                                "detractors": "specific_question",
                            },
                            "index": 1,
                        },
                    },
                    {
                        "type": "open",
                        "question": "What can we improve?",
                    },
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Question shuffling and question branching cannot be used together" in response_data["detail"]

    def test_validate_shuffling_with_branching_on_update(self):
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Survey",
            type="popover",
            questions=[
                {
                    "type": "rating",
                    "question": "How likely are you to recommend us?",
                    "scale": 10,
                    "branching": {
                        "type": "end",
                    },
                }
            ],
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "appearance": {
                    "shuffleQuestions": True,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Question shuffling and question branching cannot be used together" in response_data["detail"]

    def test_validate_branching_with_shuffling_on_update_questions(self):
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test Survey",
            type="popover",
            appearance={
                "shuffleQuestions": True,
            },
            questions=[
                {
                    "type": "open",
                    "question": "What do you think?",
                }
            ],
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "questions": [
                    {
                        "type": "rating",
                        "question": "How likely are you to recommend us?",
                        "scale": 10,
                        "branching": {
                            "type": "end",
                        },
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Question shuffling and question branching cannot be used together" in response_data["detail"]

    def test_shuffling_without_branching_is_allowed(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with just shuffling",
                "type": "popover",
                "appearance": {
                    "shuffleQuestions": True,
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "Question 1",
                    },
                    {
                        "type": "open",
                        "question": "Question 2",
                    },
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["appearance"]["shuffleQuestions"] is True

    def test_branching_without_shuffling_is_allowed(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with just branching",
                "type": "popover",
                "questions": [
                    {
                        "type": "rating",
                        "question": "How likely are you to recommend us?",
                        "scale": 10,
                        "branching": {
                            "type": "end",
                        },
                    },
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["questions"][0]["branching"]["type"] == "end"

    def test_create_survey_sanitizes_html_in_appearance_text(self) -> None:
        appearance_fields = [
            "thankYouMessageHeader",
            "thankYouMessageDescription",
            "thankYouMessageCloseButtonText",
            "introScreenHeader",
            "introScreenDescription",
            "introScreenButtonText",
        ]
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with formatted appearance text",
                "type": "popover",
                "appearance": {
                    field: f'<strong>{field}</strong><img src="invalid" onerror="void 0">'
                    for field in appearance_fields
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        for field in appearance_fields:
            sanitized_value = response.json()["appearance"][field]
            assert f"<strong>{field}</strong>" in sanitized_value
            assert "onerror" not in sanitized_value

    def test_update_survey_sanitizes_html_in_appearance_text(self) -> None:
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Survey with an updated intro",
            type="popover",
            questions=[],
        )

        response = self.client.put(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "name": survey.name,
                "type": survey.type,
                "appearance": {
                    "introScreenDescription": '<strong>Welcome</strong><img src="invalid" onerror="void 0">'
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "How are you?",
                        "description": '<strong>Details</strong><img src="invalid" onerror="void 0">',
                        "descriptionContentType": "html",
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert "<strong>Welcome</strong>" in response.json()["appearance"]["introScreenDescription"]
        assert "onerror" not in response.json()["appearance"]["introScreenDescription"]
        assert "<strong>Details</strong>" in response.json()["questions"][0]["description"]
        assert "onerror" not in response.json()["questions"][0]["description"]

    @parameterized.expand(
        [
            ("read", "get", {}),
            ("update", "patch", {"data": {"name": "Renamed survey"}, "format": "json"}),
        ]
    )
    def test_the_api_replaces_the_legacy_appearance_position(
        self, _name: str, method: str, request_kwargs: dict[str, Any]
    ) -> None:
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Survey saved with the old default position",
            type="popover",
            questions=[],
            appearance={"position": "bottom-right"},
        )

        response = getattr(self.client, method)(f"/api/projects/{self.team.id}/surveys/{survey.id}/", **request_kwargs)

        assert response.status_code == status.HTTP_200_OK, response.json()
        appearance = response.json()["appearance"]
        assert appearance["position"] == "right"
        assert SurveyAppearanceSchemaSerializer(data=appearance).is_valid()


class TestSurveyQuestionValidationWithEnterpriseFeatures(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization = self.create_organization_with_features([AvailableFeature.SURVEYS_TEXT_HTML])
        self.team = self.create_team_with_organization(self.organization)
        self.user = self.create_user_with_organization(self.organization)
        self.client.force_login(self.user)

    def test_create_survey_with_valid_question_description_content_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["questions"][0]["descriptionContentType"] == "text"

    def test_validate_question_description_content_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text/html",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Question descriptionContentType must be one of ['text', 'html']"

    def test_create_survey_with_valid_validation_rules(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with validation",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your feedback?",
                        "validation": [
                            {"type": "min_length", "value": 5},
                            {"type": "max_length", "value": 100},
                        ],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert len(response_data["questions"][0]["validation"]) == 2
        assert response_data["questions"][0]["validation"][0]["type"] == "min_length"
        assert response_data["questions"][0]["validation"][0]["value"] == 5
        assert response_data["questions"][0]["validation"][1]["type"] == "max_length"
        assert response_data["questions"][0]["validation"][1]["value"] == 100

    def test_validate_validation_rules_invalid_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with invalid validation",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your name?",
                        "validation": [{"type": "invalid_type"}],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Validation rule type must be one of" in response_data["detail"]

    def test_validate_validation_rules_negative_value(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with negative validation value",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your name?",
                        "validation": [{"type": "min_length", "value": -5}],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "must be a positive integer" in response_data["detail"]

    def test_validate_validation_rules_not_a_list(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with invalid validation",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your name?",
                        "validation": {"type": "email"},
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Question validation must be a list of validation rules"

    def test_validate_validation_rules_rule_not_object(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with invalid validation",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your name?",
                        "validation": ["email"],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Each validation rule must be an object"

    def test_validate_validation_rules_min_greater_than_max(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey with invalid validation",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's your feedback?",
                        "validation": [
                            {"type": "min_length", "value": 100},
                            {"type": "max_length", "value": 50},
                        ],
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Minimum length cannot be greater than maximum length"

    def test_create_survey_with_valid_thank_you_description_content_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "This is a thank you message",
                    "thankYouMessageDescriptionContentType": "text",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["appearance"]["thankYouMessageDescriptionContentType"] == "text"

    @parameterized.expand([("thankYouMessageDescriptionContentType",), ("introScreenDescriptionContentType",)])
    def test_validate_description_content_type(self, content_type_field: str):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "appearance": {content_type_field: "text/html"},
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == f"{content_type_field} must be one of ['text', 'html']"

    def test_create_survey_with_survey_popup_delay(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "type": "popover",
                "appearance": {
                    "surveyPopupDelaySeconds": 6000,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["appearance"]["surveyPopupDelaySeconds"] == 6000

    def test_create_survey_with_responses_limit(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "type": "popover",
                "responses_limit": 228,
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["responses_limit"] == 228
        assert Survey.objects.get(id=response_data["id"]).responses_limit == 228

    def test_validate_survey_popup_delay(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "type": "popover",
                "appearance": {
                    "surveyPopupDelaySeconds": -100,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "Survey popup delay seconds must be a positive integer"

    def test_create_survey_with_valid_question_description_content_type_html(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "<b>This is a description</b>",
                        "descriptionContentType": "html",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["questions"][0]["descriptionContentType"] == "html"
        assert response_data["questions"][0]["description"] == "<b>This is a description</b>"

    def test_create_survey_with_valid_thank_you_description_content_type_html(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "<b>This is a thank you message</b>",
                    "thankYouMessageDescriptionContentType": "html",
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert Survey.objects.filter(id=response_data["id"]).exists()
        assert response_data["appearance"]["thankYouMessageDescriptionContentType"] == "html"
        assert response_data["appearance"]["thankYouMessageDescription"] == "<b>This is a thank you message</b>"

    def test_create_survey_with_white_label(self):
        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "appearance": {
                    "thankYouMessageHeader": "Thanks for your feedback!",
                    "thankYouMessageDescription": "<b>This is a thank you message</b>",
                    "thankYouMessageDescriptionContentType": "html",
                    "whiteLabel": True,
                },
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert response_data["detail"] == "You need to upgrade to PostHog Enterprise to use white labelling"


class TestSurveyWithActions(APIBaseTest):
    def test_can_use_actions_with_properties(self):
        action = create_action(
            team=self.team,
            name="person subscribed",
            steps_json=[
                {
                    "event": "$pageview",
                    "url": "docs",
                    "url_matching": "contains",
                    "properties": [{"key": "plan", "value": "pro", "operator": "exact"}],
                }
            ],
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "conditions": {
                    "actions": {"values": [{"name": "person subscribed", "id": action.id}]},
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["conditions"]["actions"]["values"][0]["name"] == "person subscribed"
        assert response_data["conditions"]["actions"]["values"][0]["steps"][0]["properties"] == [
            {"key": "plan", "value": "pro", "operator": "exact"}
        ]

    def test_public_serializer_strips_pii_from_stale_actions_blob(self):
        # When the actions M2M is empty (e.g. the referenced actions were deleted) but conditions
        # still carries a full actions blob from an editor round-trip, the public serializer must
        # not surface anything beyond the public action fields — no created_by, team_id, etc. This
        # is the /decide leak: the blob was served verbatim to unauthenticated clients.
        from products.surveys.backend.api.survey import SurveyAPISerializer

        survey = Survey.objects.create(
            team=self.team,
            name="stale actions blob survey",
            type="popover",
            conditions={
                "actions": {
                    "values": [
                        {
                            "id": 987654321,
                            "name": "person subscribed",
                            "steps": [{"event": "$pageview"}],
                            "created_by": {
                                "id": 1,
                                "email": "employee@posthog.com",
                                "first_name": "Real",
                                "last_name": "Person",
                            },
                            "team_id": self.team.id,
                            "post_to_slack": True,
                        }
                    ]
                }
            },
        )
        assert survey.actions.count() == 0  # the stale blob is the only source of the actions

        value = SurveyAPISerializer(survey).data["conditions"]["actions"]["values"][0]
        assert set(value.keys()) <= {"id", "name", "steps"}, value
        assert "created_by" not in value
        assert "team_id" not in value
        assert "post_to_slack" not in value
        assert value["name"] == "person subscribed"

    def test_can_set_associated_actions(self):
        user_subscribed_action = create_action(
            team=self.team,
            name="user subscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        user_unsubscribed_action = create_action(
            team=self.team,
            name="user unsubscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "conditions": {
                    "actions": {
                        "values": [
                            {"name": "user subscribed", "id": user_subscribed_action.id},
                            {"name": "user unsubscribed", "id": user_unsubscribed_action.id},
                        ]
                    },
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        survey = Survey.objects.get(id=response_data["id"])
        assert survey is not None
        assert len(survey.actions.all()) == 2
        assert survey.actions.filter(name="user subscribed").exists()
        assert survey.actions.filter(name="user unsubscribed").exists()

    def test_can_remove_associated_actions(self):
        user_subscribed_action = create_action(
            team=self.team,
            name="user subscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )
        user_unsubscribed_action = create_action(
            team=self.team,
            name="user unsubscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        survey_with_actions = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="survey with actions",
            type="popover",
            questions=[{"type": "open", "question": "Why's a hedgehog?"}],
        )
        survey_with_actions.actions.set([user_subscribed_action.id, user_unsubscribed_action.id])
        survey_with_actions.save()
        assert survey_with_actions.actions.filter(name="user unsubscribed").exists()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_actions.id}/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "conditions": {
                    "actions": {"values": [{"name": "user subscribed", "id": user_subscribed_action.id}]},
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_200_OK, response_data
        survey = Survey.objects.get(id=response_data["id"])
        assert survey is not None
        assert len(survey.actions.all()) == 1
        assert survey.actions.filter(name="user subscribed").exists()
        assert not survey.actions.filter(name="user unsubscribed").exists()

    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_linking_an_action_needs_viewer_access_to_it(self) -> None:
        restricted = create_action(team=self.team, name="restricted", steps_json=[{"event": "$pageview"}])
        AccessControl.objects.create(
            team=self.team, resource="action", resource_id=str(restricted.id), access_level="none"
        )
        questions = [{"type": "open", "question": "Why's a hedgehog?"}]
        stored = Survey.objects.create(
            team=self.team, created_by=self.user, name="linked", type="popover", questions=questions
        )
        stored.actions.set([restricted.id])
        conditions = {"actions": {"values": [{"name": "restricted", "id": restricted.id}]}}
        self.client.force_login(self._create_user("survey-member@example.com"))

        created = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={"name": "new", "type": "popover", "questions": questions, "conditions": conditions},
            format="json",
        )
        edited = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{stored.id}/",
            data={"name": "renamed", "conditions": conditions},
            format="json",
        )

        assert created.status_code == status.HTTP_400_BAD_REQUEST, created.json()
        assert created.json()["attr"] == "conditions"
        assert not Survey.objects.filter(team=self.team, name="new").exists()
        assert edited.status_code == status.HTTP_200_OK, edited.json()

    @parameterized.expand([("text", "abc"), ("object", {"id": 1}), ("too_large", "9" * 30)])
    def test_linking_an_action_rejects_an_invalid_id(self, _name: str, action_id: object) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "bad action id",
                "type": "popover",
                "questions": [{"type": "open", "question": "Why's a hedgehog?"}],
                "conditions": {"actions": {"values": [{"name": "bad", "id": action_id}]}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "conditions"

    def test_can_clear_associated_actions(self):
        user_subscribed_action = create_action(
            team=self.team,
            name="user subscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )
        user_unsubscribed_action = create_action(
            team=self.team,
            name="user unsubscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        survey_with_actions = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="survey with actions",
            type="popover",
            questions=[{"type": "open", "question": "Why's a hedgehog?"}],
        )
        survey_with_actions.actions.set([user_subscribed_action.id, user_unsubscribed_action.id])
        survey_with_actions.save()
        assert survey_with_actions.actions.filter(name="user subscribed").exists()
        assert survey_with_actions.actions.filter(name="user unsubscribed").exists()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_actions.id}/",
            data={
                "name": "Notebooks beta release survey",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "conditions": {
                    "actions": {"values": []},
                },
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                        "description": "This is a description",
                        "descriptionContentType": "text",
                    }
                ],
            },
            format="json",
        )
        response_data = response.json()
        assert response.status_code == status.HTTP_200_OK, response_data
        survey = Survey.objects.get(id=response_data["id"])
        assert survey is not None
        assert len(survey.actions.all()) == 0

    def test_update_without_conditions_keeps_associated_actions(self):
        action = create_action(
            team=self.team,
            name="user subscribed",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )
        survey_with_actions = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="survey with actions",
            type="popover",
            questions=[{"type": "open", "question": "Why's a hedgehog?"}],
            conditions={"actions": {"values": [{"id": action.id}]}},
        )
        survey_with_actions.actions.set([action.id])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_with_actions.id}/",
            data={"name": "renamed survey"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert list(Survey.objects.get(id=survey_with_actions.id).actions.values_list("id", flat=True)) == [action.id]


class TestGetSurveyConditionsActionSanitization(SimpleTestCase):
    def test_public_action_serializer_strips_non_public_fields_from_stale_blob(self) -> None:
        # /decide PII leak guard (no DB): when the actions M2M is empty and
        # get_survey_conditions_with_actions falls back to a stale conditions blob, it must project
        # each value down to the caller serializer's own fields, so nothing extra (created_by,
        # team_id, ...) reaches the public payload.
        from products.surveys.backend.api.survey import SurveyAPIActionSerializer, get_survey_conditions_with_actions

        class _EmptyActions:
            def all(self) -> list:
                return []

        class _StubSurvey:
            def __init__(self) -> None:
                self.actions = _EmptyActions()
                self.conditions = {
                    "actions": {
                        "values": [
                            {
                                "id": 1,
                                "name": "person subscribed",
                                "steps": [{"event": "$pageview"}],
                                "created_by": {"id": 1, "email": "employee@posthog.com", "first_name": "Real"},
                                "team_id": 5,
                                "post_to_slack": True,
                            }
                        ]
                    }
                }

        conditions = get_survey_conditions_with_actions(_StubSurvey(), SurveyAPIActionSerializer)  # type: ignore[arg-type]
        assert conditions is not None
        value = conditions["actions"]["values"][0]
        assert set(value.keys()) <= {"id", "name", "steps"}, value
        assert "created_by" not in value
        assert value["name"] == "person subscribed"


class TestSurveyQuestionSchema(SimpleTestCase):
    @parameterized.expand([("validation", True), ("translations", False)])
    def test_nullability_matches_runtime_validation(self, field: str, allows_null: bool) -> None:
        question = {"type": "open", "question": "How was your experience?", field: None}
        runtime_serializer = SurveySerializerCreateUpdateOnly()
        schema_serializer = SurveyOpenQuestionSchemaSerializer(data=question)

        if allows_null:
            assert runtime_serializer.validate_questions([question]) == [question]
        else:
            with pytest.raises(serializers.ValidationError, match="translations must be an object"):
                runtime_serializer.validate_questions([question])

        assert schema_serializer.is_valid() == allows_null, schema_serializer.errors


class TestSurveyAppearanceSchema(SimpleTestCase):
    def test_documented_schema_keeps_every_supported_appearance_key(self) -> None:
        appearance = {
            **DEFAULT_SURVEY_APPEARANCE,
            **{field: f"{field} text" for field in SURVEY_APPEARANCE_HTML_FIELDS},
            "inputTextColor": "black",
        }
        serializer = SurveyAppearanceSchemaSerializer(data=appearance)

        assert serializer.is_valid(), serializer.errors
        assert set(serializer.validated_data) == set(appearance)

    def test_legacy_position_becomes_a_documented_position(self) -> None:
        normalized = normalize_survey_appearance({**DEFAULT_SURVEY_APPEARANCE, "position": "bottom-right"})
        serializer = SurveyAppearanceSchemaSerializer(data=normalized)

        assert normalized["position"] == "right"
        assert serializer.is_valid(), serializer.errors


@time_machine.travel("2024-12-12 00:00:00", tick=False)
class TestSurveyResponseSampling(APIBaseTest):
    def _create_survey_with_sampling_limits(
        self,
        response_sampling_interval_type,
        response_sampling_interval,
        response_sampling_limit,
        response_sampling_start_date,
    ) -> Survey:
        random_id = generate("1234567890abcdef", 10)
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": f"Survey with adaptive response collection {random_id}",
                "description": "Collect survey responses over a period of time",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                    }
                ],
                "response_sampling_interval_type": response_sampling_interval_type,
                "response_sampling_interval": response_sampling_interval,
                "response_sampling_limit": response_sampling_limit,
                "response_sampling_start_date": response_sampling_start_date,
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        survey = Survey.objects.get(id=response_data["id"])
        return survey

    def test_can_create_survey_with_adaptive_responses(self):
        survey = self._create_survey_with_sampling_limits("day", 10, 500, datetime(2024, 12, 12))
        assert survey.response_sampling_daily_limits is not None
        schedule = json.loads(survey.response_sampling_daily_limits)
        self.assertEqual(len(schedule), 10)
        for day, entry in enumerate(schedule):
            self.assertEqual(entry["daily_response_limit"], 50 * (day + 1))
            self.assertEqual(entry["rollout_percentage"], 10 * (day + 1))

    def test_can_remove_adaptive_response_sampling(self):
        survey = self._create_survey_with_sampling_limits("day", 10, 500, datetime(2024, 12, 12))
        assert survey.response_sampling_daily_limits is not None
        schedule = json.loads(survey.response_sampling_daily_limits)
        self.assertEqual(len(schedule), 10)
        for day, entry in enumerate(schedule):
            self.assertEqual(entry["daily_response_limit"], 50 * (day + 1))
            self.assertEqual(entry["rollout_percentage"], 10 * (day + 1))

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "response_sampling_interval_type": None,
                "response_sampling_interval": None,
                "response_sampling_limit": None,
                "response_sampling_start_date": None,
            },
        )
        response_data = response.json()
        survey = Survey.objects.get(id=response_data["id"])
        assert survey.response_sampling_daily_limits is None

    def test_can_create_targeting_flag_if_does_not_exist(self):
        survey = self._create_survey_with_sampling_limits("day", 10, 500, datetime(2024, 12, 12))
        assert survey.response_sampling_daily_limits is not None
        assert survey.internal_response_sampling_flag is not None
        assert survey.internal_response_sampling_flag.filters == {
            "groups": [
                {"properties": [], "rollout_percentage": 100, "variant": "", "aggregation_group_type_index": None}
            ],
            "aggregation_group_type_index": None,
        }


class TestSurveysRecurringIterations(APIBaseTest):
    def _create_recurring_survey(self) -> Survey:
        random_id = generate("1234567890abcdef", 10)
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": f"Recurring NPS Survey {random_id}",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                    }
                ],
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )

        response_data = response.json()
        assert response_data["iteration_start_dates"] is None
        assert response_data["current_iteration"] is None
        survey = Survey.objects.get(id=response_data["id"])
        return survey

    def _create_non_recurring_survey(self) -> Survey:
        random_id = generate("1234567890abcdef", 10)
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": f"Recurring NPS Survey {random_id}",
                "description": "Get feedback on the new notebooks feature",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What's a survey?",
                    }
                ],
            },
        )

        response_data = response.json()
        survey = Survey.objects.get(id=response_data["id"])
        return survey

    def test_can_create_recurring_survey(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1

    def test_can_create_and_launch_recurring_survey(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1

    def test_can_set_internal_targeting_flag(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1
        survey.refresh_from_db()
        assert survey.internal_targeting_flag is not None
        survey_id = response_data["id"]
        user_submitted_dismissed_filter = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [
                        {
                            "key": f"$survey_dismissed/{survey_id}/1",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                        {
                            "key": f"$survey_responded/{survey_id}/1",
                            "type": "person",
                            "value": "is_not_set",
                            "operator": "is_not_set",
                        },
                    ],
                    "aggregation_group_type_index": None,
                }
            ],
            "aggregation_group_type_index": None,
        }

        assert survey.internal_targeting_flag.filters == user_submitted_dismissed_filter

    @time_machine.travel("2024-05-22 14:40:09", tick=False)
    def test_iterations_always_start_from_start_date(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now(), "iteration_count": 2, "iteration_frequency_days": 30},
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1
        assert response_data["iteration_start_dates"] == ["2024-05-22T14:40:09Z", "2024-06-21T14:40:09Z"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"iteration_count": 4, "iteration_frequency_days": 30},
        )
        response_data = response.json()
        assert len(response_data["iteration_start_dates"]) == 4
        assert response_data["iteration_start_dates"] == [
            "2024-05-22T14:40:09Z",
            "2024-06-21T14:40:09Z",
            "2024-07-21T14:40:09Z",
            "2024-08-20T14:40:09Z",
        ]

    def test_cannot_reduce_iterations_lt_current_iteration(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1

        survey.refresh_from_db()
        survey.current_iteration = 2
        survey.save()
        flags_before = FeatureFlag.objects.filter(team=self.team).count()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 1,
                "iteration_frequency_days": 30,
                "targeting_flag_filters": {"groups": [{"properties": [], "rollout_percentage": 25}]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Cannot change survey recurrence to 1, should be at least 2"
        assert FeatureFlag.objects.filter(team=self.team).count() == flags_before

    @parameterized.expand(
        [
            ("once", "once", {"iteration_count": 2}),
            ("null", None, {"iteration_count": 2}),
            ("once_from_open_ended", "once", {"repeat_until_stopped": True}),
        ]
    )
    def test_switching_schedule_to_non_recurring_clears_iteration_fields(
        self, _name: str, schedule: Optional[str], repeat_payload: dict
    ):
        survey = self._create_recurring_survey()
        self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"start_date": datetime.now(), "iteration_frequency_days": 30, **repeat_payload},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"schedule": schedule},
        )

        assert response.status_code == status.HTTP_200_OK
        response_data = response.json()
        assert response_data["schedule"] == schedule
        assert response_data["iteration_count"] is None
        assert response_data["iteration_frequency_days"] is None
        assert response_data["iteration_start_dates"] == []
        assert response_data["current_iteration"] is None
        assert response_data["repeat_until_stopped"] is False

    @parameterized.expand(
        [
            ("schedule_omitted", {}, {"iteration_count": 2}, 2),
            ("schedule_null", {"schedule": None}, {"iteration_count": 2}, 2),
            # Open-ended keeps the current and the next window; the count the caller sent is dropped.
            ("open_ended", {}, {"iteration_count": 5, "repeat_until_stopped": True}, None),
        ]
    )
    def test_setting_iterations_without_a_schedule_marks_the_survey_recurring(
        self, _name: str, schedule_payload: dict, repeat_payload: dict, expected_iteration_count: Optional[int]
    ):
        survey = self._create_non_recurring_survey()
        assert survey.schedule == Survey.Schedule.ONCE

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now(),
                "iteration_frequency_days": 30,
                **repeat_payload,
                **schedule_payload,
            },
        )

        assert response.status_code == status.HTTP_200_OK
        response_data = response.json()
        assert response_data["schedule"] == "recurring"
        assert response_data["iteration_count"] == expected_iteration_count
        assert response_data["iteration_frequency_days"] == 30
        assert len(response_data["iteration_start_dates"]) == 2

    @parameterized.expand(
        [
            # A fixed count sent alone ends an open-ended schedule instead of being stored and ignored.
            ("count_ends_open_ended", True, {"iteration_count": 5}, 200, ("recurring", 5, 30, False)),
            ("flag_off_without_a_count", True, {"repeat_until_stopped": False}, 400, None),
            ("flag_null_without_a_count", True, {"repeat_until_stopped": None}, 400, None),
            (
                "flag_with_zero_frequency",
                False,
                {"repeat_until_stopped": True, "iteration_frequency_days": 0},
                400,
                None,
            ),
            ("flag_on_a_once_survey", False, {"repeat_until_stopped": True}, 200, ("recurring", None, 30, True)),
            ("count_zero_turns_repeats_off", True, {"iteration_count": 0}, 200, ("recurring", 0, 30, False)),
            ("frequency_cleared_on_open_ended", True, {"iteration_frequency_days": None}, 400, None),
        ]
    )
    def test_patching_repeat_until_stopped(
        self, _name: str, open_ended: bool, payload: dict, expected_status: int, expected: Optional[tuple]
    ):
        survey = self._create_non_recurring_survey()
        Survey.objects.filter(pk=survey.pk).update(
            schedule=Survey.Schedule.RECURRING if open_ended else Survey.Schedule.ONCE,
            repeat_until_stopped=open_ended,
            iteration_frequency_days=30,
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/surveys/{survey.id}/", data=payload, format="json")

        assert response.status_code == expected_status
        if expected is not None:
            data = response.json()
            assert (
                data["schedule"],
                data["iteration_count"],
                data["iteration_frequency_days"],
                data["repeat_until_stopped"],
            ) == expected

    def test_can_handle_non_nil_current_iteration(self):
        survey = self._create_non_recurring_survey()
        survey.current_iteration = 2
        survey.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )
        assert response.status_code == status.HTTP_200_OK

    def test_guards_for_nil_iteration_count(self):
        survey = self._create_recurring_survey()
        survey.current_iteration = 2
        survey.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        survey.refresh_from_db()
        self.assertIsNotNone(survey.current_iteration)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 3,
                "iteration_frequency_days": 30,
            },
        )
        assert response.status_code == status.HTTP_200_OK

    def test_can_turn_off_recurring_schedule(self):
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 0,
            },
        )
        response_data = response.json()
        assert len(response_data["iteration_start_dates"]) == 0
        assert response_data["current_iteration"] is None

    def test_can_stop_and_resume_survey(self):
        # start the survey with a recurring schedule
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1

        survey.refresh_from_db()

        # now stop  the survey with a recurring schedule
        survey = self._create_recurring_survey()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "start_date": datetime.now() - timedelta(days=1),
                "end_date": datetime.now() + timedelta(days=2),
                "iteration_count": 2,
                "iteration_frequency_days": 30,
            },
        )
        response_data = response.json()
        assert response_data["iteration_start_dates"] is not None
        assert len(response_data["iteration_start_dates"]) == 2
        assert response_data["current_iteration"] == 1


class TestSurveyAPITokens(PersonalAPIKeysBaseTest, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["survey:read"]
        self.key.save()

    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count_works_with_survey_read(self):
        survey_counts = {
            "d63bb580-01af-4819-aae5-edcf7ef2044f": 3,
            "fe7c4b62-8fc9-401e-b483-e4ff98fd13d5": 6,
            "daed7689-d498-49fe-936f-e85554351b6c": 100,
        }

        earliest_survey = Survey.objects.create(team_id=self.team.id)
        earliest_survey.start_date = datetime.now() - timedelta(days=101)
        earliest_survey.save()

        for survey_id, count in survey_counts.items():
            for _ in range(count):
                _create_event(
                    event="survey sent",
                    team=self.team,
                    distinct_id=self.user.id,
                    properties={"$survey_id": survey_id},
                    timestamp=datetime.now() - timedelta(days=count),
                )

        response = self._do_request(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data, survey_counts)

    @parameterized.expand(
        [
            ("survey_only", ["survey:read"]),
            ("without_export_read", ["survey:read", "session_recording:read"]),
        ]
    )
    def test_site_snapshot_needs_every_scope_its_image_needs(self, _name: str, scopes: list[str]):
        self.key.scopes = scopes
        self.key.save()
        survey = Survey.objects.create(team=self.team, name="Draft", type="popover")

        response = self._do_request(f"/api/projects/{self.team.id}/surveys/{survey.id}/site_snapshot/?device=desktop")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestResponsesCount(ClickhouseTestMixin, APIBaseTest):
    @snapshot_clickhouse_queries
    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count(self):
        survey_counts = {
            "d63bb580-01af-4819-aae5-edcf7ef2044f": 3,
            "fe7c4b62-8fc9-401e-b483-e4ff98fd13d5": 6,
            "daed7689-d498-49fe-936f-e85554351b6c": 100,
        }

        earliest_survey = Survey.objects.create(team_id=self.team.id)
        earliest_survey.start_date = datetime.now() - timedelta(days=101)
        earliest_survey.save()

        for survey_id, count in survey_counts.items():
            for _ in range(count):
                _create_event(
                    event="survey sent",
                    team=self.team,
                    distinct_id=self.user.id,
                    properties={"$survey_id": survey_id},
                    timestamp=datetime.now() - timedelta(days=count),
                )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data, survey_counts)

    @snapshot_clickhouse_queries
    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count_only_after_first_survey_started(self):
        survey_counts = {
            "d63bb580-01af-4819-aae5-edcf7ef2044f": 3,
            "fe7c4b62-8fc9-401e-b483-e4ff98fd13d5": 6,
            "daed7689-d498-49fe-936f-e85554351b6c": 100,
        }

        expected_survey_counts = {
            "d63bb580-01af-4819-aae5-edcf7ef2044f": 3,
            "fe7c4b62-8fc9-401e-b483-e4ff98fd13d5": 6,
        }

        earliest_survey = Survey.objects.create(team_id=self.team.id)
        earliest_survey.start_date = datetime.now() - timedelta(days=6)
        earliest_survey.save()

        for survey_id, count in survey_counts.items():
            for _ in range(count):
                _create_event(
                    event="survey sent",
                    team=self.team,
                    distinct_id=self.user.id,
                    properties={"$survey_id": survey_id},
                    timestamp=datetime.now() - timedelta(days=count),
                )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data, expected_survey_counts)

    def test_responses_count_zero_responses(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data, {})

    @snapshot_clickhouse_queries
    @time_machine.travel("2024-06-11 11:00:00", tick=False)
    def test_responses_count_with_partial_responses(self):
        survey1_id = str(uuid.uuid4())
        survey2_id = str(uuid.uuid4())

        sub_id_1 = str(uuid.uuid4())  # Submission ID for survey 1, user 1
        sub_id_2 = str(uuid.uuid4())  # Submission ID for survey 1, user 2
        sub_id_3 = str(uuid.uuid4())  # Submission ID for survey 2, user 1

        user_1_did = str(uuid.uuid4())
        user_2_did = str(uuid.uuid4())

        # Need at least one survey with a start date for the query to work
        Survey.objects.create(team_id=self.team.id, id=survey1_id, start_date=datetime.now() - timedelta(days=1))

        events_data = [
            # Survey 1, User 1: Legacy + 2 partials (latest should count)
            {
                "event": "survey sent",
                "distinct_id": user_1_did,
                "timestamp": "2024-06-11 10:00:00",
                "properties": {"$survey_id": survey1_id, "$response": "legacy"},
            },
            {
                "event": "survey sent",
                "distinct_id": user_1_did,
                "timestamp": "2024-06-11 10:05:00",
                "properties": {"$survey_id": survey1_id, "$survey_submission_id": sub_id_1, "$response": "partial1"},
            },
            {
                "event": "survey sent",
                "distinct_id": user_1_did,
                "timestamp": "2024-06-11 10:06:00",  # Latest for sub_id_1
                "properties": {"$survey_id": survey1_id, "$survey_submission_id": sub_id_1, "$response": "partial2"},
            },
            # Survey 1, User 2: One partial submission
            {
                "event": "survey sent",
                "distinct_id": user_2_did,
                "timestamp": "2024-06-11 10:10:00",
                "properties": {
                    "$survey_id": survey1_id,
                    "$survey_submission_id": sub_id_2,
                    "$response": "user2_partial",
                },
            },
            # Survey 2, User 1: One partial submission
            {
                "event": "survey sent",
                "distinct_id": user_1_did,
                "timestamp": "2024-06-11 10:15:00",
                "properties": {
                    "$survey_id": survey2_id,
                    "$survey_submission_id": sub_id_3,
                    "$response": "survey2_partial",
                },
            },
            # Survey 2, User 2: Legacy
            {
                "event": "survey sent",
                "distinct_id": user_2_did,
                "timestamp": "2024-06-11 10:20:00",
                "properties": {"$survey_id": survey2_id, "$response": "survey2_legacy"},
            },
            # An old event outside the implicit time range (based on survey start date)
            {
                "event": "survey sent",
                "distinct_id": user_1_did,
                "timestamp": "2024-06-09 10:00:00",
                "properties": {"$survey_id": survey1_id, "$response": "too_old"},
            },
        ]

        for event_data in events_data:
            _create_event(
                team=self.team,
                event=event_data["event"],
                distinct_id=event_data["distinct_id"],
                timestamp=event_data["timestamp"],
                properties=event_data["properties"],
            )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()

        # Expected counts:
        # Survey 1: 1 (legacy) + 1 (latest for sub_id_1) + 1 (sub_id_2) = 3
        # Survey 2: 1 (sub_id_3) + 1 (legacy) = 2
        expected_counts = {
            survey1_id: 3,
            survey2_id: 2,
        }

        self.assertEqual(data, expected_counts)

    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count_returns_more_surveys_than_the_hogql_default_limit(self):
        Survey.objects.create(team_id=self.team.id, start_date=datetime.now() - timedelta(days=1))
        survey_ids = [str(uuid.uuid4()) for _ in range(DEFAULT_RETURNED_ROWS + 1)]
        for survey_id in survey_ids:
            _create_event(
                event="survey sent",
                team=self.team,
                distinct_id=self.user.id,
                properties={"$survey_id": survey_id},
                timestamp=datetime.now(),
            )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), dict.fromkeys(survey_ids, 1))

    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count_excludes_archived_responses(self):
        survey_id = str(uuid.uuid4())
        response_uuid = str(uuid.uuid4())

        survey = Survey.objects.create(
            team_id=self.team.id, id=survey_id, start_date=datetime.now() - timedelta(days=5)
        )

        _create_event(
            event="survey sent",
            team=self.team,
            distinct_id=self.user.id,
            properties={"$survey_id": survey_id},
            event_uuid=response_uuid,
            timestamp=datetime.now() - timedelta(days=3),
        )

        # Before archiving - should count the response
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data[survey_id], 1)

        # Archive the response
        SurveyResponseArchive.objects.create(team=self.team, survey=survey, response_uuid=response_uuid)

        # After archiving, default behavior should still include archived
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data[survey_id], 1)

        # With exclude_archived=true - should not count
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count?exclude_archived=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data.get(survey_id, 0), 0)

    @time_machine.travel("2024-05-01 14:40:09", tick=False)
    def test_responses_count_filters_by_survey_ids(self):
        survey_id_1 = str(uuid.uuid4())
        survey_id_2 = str(uuid.uuid4())
        survey_id_3 = str(uuid.uuid4())

        Survey.objects.create(team_id=self.team.id, id=survey_id_1, start_date=datetime.now() - timedelta(days=10))

        for survey_id, count in [(survey_id_1, 5), (survey_id_2, 3), (survey_id_3, 7)]:
            for _ in range(count):
                _create_event(
                    event="survey sent",
                    team=self.team,
                    distinct_id=self.user.id,
                    properties={"$survey_id": survey_id},
                    timestamp=datetime.now() - timedelta(days=1),
                )

        # Without filter - should return all surveys
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data[survey_id_1], 5)
        self.assertEqual(data[survey_id_2], 3)
        self.assertEqual(data[survey_id_3], 7)

        # Filter to single survey
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count?survey_ids={survey_id_1}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data, {survey_id_1: 5})

        # Filter to multiple surveys
        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/responses_count?survey_ids={survey_id_1},{survey_id_2}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data, {survey_id_1: 5, survey_id_2: 3})

        # Filter with spaces around IDs (should be trimmed)
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count?survey_ids= {survey_id_3} ")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data, {survey_id_3: 7})

        # Empty survey_ids should return all
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count?survey_ids=")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data), 3)


class TestSurveyStats(ClickhouseTestMixin, APIBaseTest):
    @parameterized.expand([("survey dismissed",), ("survey abandoned",)])
    def test_partially_completed_closures_count_as_responses(self, event_name: str) -> None:
        survey = Survey.objects.create(
            team=self.team,
            name="Partial responses",
            questions=[{"type": "open", "question": "What could we improve?"}],
            start_date=datetime(2024, 6, 1, tzinfo=UTC),
        )
        create_person(team=self.team, distinct_ids=["respondent"])
        for index, partially_completed in enumerate([True, False]):
            _create_event(
                team=self.team,
                event=event_name,
                distinct_id="respondent",
                timestamp=f"2024-06-10 10:0{index}:00",
                properties={
                    "$survey_id": str(survey.id),
                    "$survey_submission_id": f"submission-{index}",
                    "$survey_partially_completed": partially_completed,
                    **({"$survey_response": "More examples"} if partially_completed else {}),
                },
            )
        flush_persons_and_events()

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["stats"]["survey sent"]["total_count"], 1)
        self.assertEqual(
            response.json()["stats"]["survey dismissed"]["total_count"], int(event_name == "survey dismissed")
        )
        counts = self.client.get(f"/api/projects/{self.team.id}/surveys/responses_count")
        self.assertEqual(counts.status_code, status.HTTP_200_OK)
        self.assertEqual(counts.json(), {str(survey.id): 1})

    def test_survey_stats_nonexistent_survey(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/12345/stats/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_survey_stats_zero_responses(self):
        survey = Survey.objects.create(
            team=self.team,
            name="My Survey",
            type="popover",
            questions=[{"type": "open", "question": "What's your favorite color?"}],
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        stats = data["stats"]
        for event_type in ["survey shown", "survey dismissed", "survey sent"]:
            self.assertEqual(stats[event_type]["total_count"], 0)
            self.assertEqual(stats[event_type]["unique_persons"], 0)
            self.assertEqual(stats[event_type]["first_seen"], None)
            self.assertEqual(stats[event_type]["last_seen"], None)

        rates = data["rates"]
        self.assertEqual(rates["response_rate"], 0.0)
        self.assertEqual(rates["dismissal_rate"], 0.0)

    def test_global_stats_no_surveys(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        stats = data["stats"]
        self.assertEqual(stats, {})
        rates = data["rates"]
        self.assertEqual(rates["response_rate"], 0.0)
        self.assertEqual(rates["dismissal_rate"], 0.0)

    def test_global_stats_archived_surveys(self):
        # Create one active and one archived survey
        active_survey = Survey.objects.create(
            team=self.team,
            name="Active Survey",
            type="popover",
            questions=[{"type": "open", "question": "Question?"}],
        )
        archived_survey = Survey.objects.create(
            team=self.team,
            name="Archived Survey",
            type="popover",
            questions=[{"type": "open", "question": "Question?"}],
            archived=True,
        )

        user_1 = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])
        user_2 = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])

        # Insert events for both surveys
        events = [
            # Active survey events
            ("survey shown", "2024-05-01 12:00:00", user_1.distinct_ids[0], active_survey.id),
            ("survey sent", "2024-05-01 12:01:00", user_1.distinct_ids[0], active_survey.id),
            ("survey shown", "2024-05-01 12:00:00", user_1.distinct_ids[0], active_survey.id),
            ("survey sent", "2024-05-01 12:01:00", user_1.distinct_ids[0], active_survey.id),
            # Archived survey events
            ("survey shown", "2024-05-01 13:00:00", user_2.distinct_ids[0], archived_survey.id),
            ("survey sent", "2024-05-01 13:01:00", user_2.distinct_ids[0], archived_survey.id),
        ]

        for event, timestamp, distinct_id, survey_id in events:
            _create_event(
                team=self.team,
                event=event,
                distinct_id=distinct_id,
                timestamp=timestamp,
                properties={"$survey_id": str(survey_id)},
            )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        stats = data["stats"]

        # Should only include stats from active survey
        self.assertEqual(stats["survey shown"]["total_count"], 2)
        self.assertEqual(stats["survey sent"]["total_count"], 2)
        self.assertEqual(stats["survey shown"]["unique_persons"], 1)
        self.assertEqual(stats["survey sent"]["unique_persons"], 1)

        rates = data["rates"]
        self.assertEqual(rates["response_rate"], 100.0)  # 1 sent / 1 shown
        self.assertEqual(rates["dismissal_rate"], 0.0)  # 0 dismissed / 1 shown

    @time_machine.travel("2024-06-10 10:00:00", tick=False)
    def test_survey_stats_partial_responses(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Partial Response Survey",
            type="popover",
            questions=[{"type": "open", "question": "How are you?"}],
            start_date=datetime(2024, 6, 10, 8, 0, 0, tzinfo=UTC),
            enable_partial_responses=True,  # Enable partial responses
        )
        sub_id_1 = str(uuid.uuid4())
        sub_id_2 = str(uuid.uuid4())
        user_1 = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])
        user_2 = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])
        user_3 = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])

        # Events:
        # user_1: shown -> sent (legacy) -> sent (partial 1, ts1) -> sent (partial 1, ts2)
        # user_2: shown -> dismissed -> sent (partial 2)
        events_data = [
            {
                "event": "survey shown",
                "distinct_id": user_1.distinct_ids[0],
                "timestamp": "2024-06-10 09:00:00",
                "properties": {"$survey_id": str(survey.id)},
            },
            {
                "event": "survey shown",
                "distinct_id": user_2.distinct_ids[0],
                "timestamp": "2024-06-10 09:01:00",
                "properties": {"$survey_id": str(survey.id)},
            },
            {
                "event": "survey shown",
                "distinct_id": user_3.distinct_ids[0],
                "timestamp": "2024-06-10 09:01:00",
                "properties": {"$survey_id": str(survey.id)},
            },
            {
                "event": "survey dismissed",
                "distinct_id": user_3.distinct_ids[0],
                "timestamp": "2024-06-10 09:02:00",
                "properties": {"$survey_id": str(survey.id)},
            },
            # Legacy submission (no submission_id)
            {
                "event": "survey sent",
                "distinct_id": user_1.distinct_ids[0],
                "timestamp": "2024-06-10 09:05:00",
                "properties": {"$survey_id": str(survey.id), "$survey_response_question_id": "ok"},
            },
            # Partial submission 1, first event
            {
                "event": "survey sent",
                "distinct_id": user_1.distinct_ids[0],
                "timestamp": "2024-06-10 09:10:00",
                "properties": {
                    "$survey_id": str(survey.id),
                    "$survey_submission_id": sub_id_1,
                    "$survey_response_question_id": "good",
                },
            },
            # Partial submission 1, second (later) event - should be the one counted for sub_id_1
            {
                "event": "survey sent",
                "distinct_id": user_1.distinct_ids[0],
                "timestamp": "2024-06-10 09:11:00",
                "properties": {
                    "$survey_id": str(survey.id),
                    "$survey_submission_id": sub_id_1,
                    "$survey_response_question_id": "great",
                },
            },
            # Partial submission 2
            {
                "event": "survey sent",
                "distinct_id": user_2.distinct_ids[0],
                "timestamp": "2024-06-10 09:15:00",
                "properties": {
                    "$survey_id": str(survey.id),
                    "$survey_submission_id": sub_id_2,
                    "$survey_response_question_id": "fine",
                },
            },
        ]

        for event in events_data:
            _create_event(
                team=self.team,
                event=event["event"],
                distinct_id=event["distinct_id"],
                timestamp=event["timestamp"],
                properties=event["properties"],
            )

        flush_persons_and_events()

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data: dict[str, Any] = response.json()
        stats: dict[str, Any] = data["stats"]  # Use Any for the inner value type

        # Check counts based on unique events/persons
        self.assertEqual(stats["survey shown"]["total_count"], 3)
        self.assertEqual(stats["survey shown"]["unique_persons"], 3)

        self.assertEqual(stats["survey dismissed"]["total_count"], 1)
        self.assertEqual(stats["survey dismissed"]["unique_persons"], 1)

        # Check 'survey sent' stats - should count unique submissions
        # 1 legacy + 1 for sub_id_1 (latest) + 1 for sub_id_2 = 3 unique submissions
        self.assertEqual(stats["survey sent"]["total_count"], 3)
        # user_1 submitted legacy and sub_id_1, user_2 submitted sub_id_2
        self.assertEqual(stats["survey sent"]["unique_persons"], 2)

        # Check rates (based on unique persons)
        # Re-assign rates here, as the previous assignment might have type issues
        rates_reassigned: dict[str, float] = data["rates"]
        # (Unique persons sent / Unique persons shown) * 100 = (2 / 2) * 100 = 100.0
        self.assertEqual(rates_reassigned["response_rate"], 100.0)
        # (Unique persons dismissed / Unique persons shown) * 100 = (1 / 3) * 100 = 33.33
        self.assertEqual(rates_reassigned["dismissal_rate"], 33.33)

    @time_machine.travel("2024-06-10 10:00:00", tick=False)
    def test_survey_stats_uses_created_at_when_start_date_is_missing(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Created At Fallback Survey",
            type="popover",
            questions=[{"type": "open", "question": "How are you?"}],
        )
        user = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])

        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id=user.distinct_ids[0],
            timestamp="2024-06-09 23:59:00",
            properties={"$survey_id": str(survey.id)},
        )
        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id=user.distinct_ids[0],
            timestamp="2024-06-10 10:01:00",
            properties={"$survey_id": str(survey.id)},
        )

        flush_persons_and_events()

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["stats"]["survey sent"]["total_count"], 1)
        self.assertEqual(data["stats"]["survey sent"]["unique_persons"], 1)

    @time_machine.travel("2024-05-01 12:00:00", tick=False)
    def test_survey_stats_excludes_archived_responses(self):
        survey = Survey.objects.create(
            team=self.team,
            name="Archive Test Survey",
            type="popover",
            questions=[{"type": "open", "question": "What?"}],
            start_date=datetime(2024, 5, 1, 9, 0, 0, tzinfo=UTC),
        )

        response_uuid = str(uuid.uuid4())
        user = create_person(team=self.team, distinct_ids=[str(uuid.uuid4())])

        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id=user.distinct_ids[0],
            timestamp="2024-05-01 10:00:00",
            properties={"$survey_id": str(survey.id)},
            event_uuid=response_uuid,
        )

        # Before archiving
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["stats"]["survey sent"]["total_count"], 1)

        # Archive the response
        SurveyResponseArchive.objects.create(team=self.team, survey=survey, response_uuid=response_uuid)

        # After archiving, default behavior should still include archived
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["stats"]["survey sent"]["total_count"], 1)

        # With exclude_archived=true - should not count
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/?exclude_archived=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["stats"]["survey sent"]["total_count"], 0)

    def test_linked_flag_in_another_config_format_links_but_cannot_pick_a_variant(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="other-format",
            created_by=self.user,
            filters={"version": 2, "return_type": "boolean", "default_value": False, "rules": []},
        )
        questions = [{"type": "open", "question": "How is it?"}]

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Variant Survey",
                "type": "popover",
                "linked_flag_id": flag.id,
                "conditions": {"linkedFlagVariant": "control"},
                "questions": questions,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "configuration format" in response.json()["detail"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={"name": "Linked Survey", "type": "popover", "linked_flag_id": flag.id, "questions": questions},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["linked_flag"]["id"] == flag.id

    def test_create_survey_with_valid_linked_flag_variant(self):
        """Test creating a survey with a valid linkedFlagVariant"""
        # Create a multivariate feature flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-ab-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "treatment", "rollout_percentage": 50},
                    ]
                },
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Variant Survey",
                "type": "popover",
                "linked_flag_id": flag.id,
                "conditions": {"linkedFlagVariant": "control"},
                "questions": [{"type": "open", "question": "How is the control version?"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        survey_data = response.json()
        self.assertEqual(survey_data["linked_flag"]["id"], flag.id)
        self.assertEqual(survey_data["conditions"]["linkedFlagVariant"], "control")

    def test_create_survey_with_invalid_linked_flag_variant(self):
        """Test creating a survey with an invalid linkedFlagVariant"""
        # Create a multivariate feature flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-ab-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "treatment", "rollout_percentage": 50},
                    ]
                },
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Invalid Variant Survey",
                "type": "popover",
                "linked_flag_id": flag.id,
                "conditions": {"linkedFlagVariant": "non_existent_variant"},
                "questions": [{"type": "open", "question": "Test question"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertIn("Feature flag variant 'non_existent_variant' does not exist", error_data["detail"])
        self.assertIn("Available variants: control, treatment", error_data["detail"])

    def test_create_survey_with_linked_flag_variant_any(self):
        """Test creating a survey with linkedFlagVariant set to 'any'"""
        # Create a multivariate feature flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-multivariate-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "variant_a", "rollout_percentage": 33},
                        {"key": "variant_b", "rollout_percentage": 33},
                        {"key": "variant_c", "rollout_percentage": 34},
                    ]
                },
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Any Variant Survey",
                "type": "popover",
                "linked_flag_id": flag.id,
                "conditions": {"linkedFlagVariant": "any"},
                "questions": [{"type": "open", "question": "How is the feature?"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        survey_data = response.json()
        self.assertEqual(survey_data["linked_flag"]["id"], flag.id)
        self.assertEqual(survey_data["conditions"]["linkedFlagVariant"], "any")

    def test_create_survey_with_linked_flag_variant_no_variants(self):
        """Test creating a survey with linkedFlagVariant when flag has no variants"""
        # Create a simple feature flag without variants
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="simple-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "No Variants Survey",
                "type": "popover",
                "linked_flag_id": flag.id,
                "conditions": {"linkedFlagVariant": "some_variant"},
                "questions": [{"type": "open", "question": "Test question"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertIn(
            "Feature flag variant 'some_variant' specified but the linked feature flag has no variants",
            error_data["detail"],
        )

    def test_create_survey_with_linked_flag_variant_without_flag_id(self):
        """Test creating a survey with linkedFlagVariant but no linked_flag_id"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "No Flag ID Survey",
                "type": "popover",
                "conditions": {"linkedFlagVariant": "some_variant"},
                "questions": [{"type": "open", "question": "Test question"}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertEqual(error_data["detail"], "linkedFlagVariant can only be used when a linked_flag_id is specified")

    def test_update_survey_with_valid_linked_flag_variant(self):
        """Test updating a survey to add a valid linkedFlagVariant"""
        # Create a multivariate feature flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="update-test-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [{"key": "alpha", "rollout_percentage": 50}, {"key": "beta", "rollout_percentage": 50}]
                },
            },
        )

        # Create a survey without variant
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Update Test Survey",
            type="popover",
            questions=[{"type": "open", "question": "Initial question"}],
        )

        # Update survey to add feature flag and variant
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"linked_flag_id": flag.id, "conditions": {"linkedFlagVariant": "alpha"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        survey_data = response.json()
        self.assertEqual(survey_data["linked_flag"]["id"], flag.id)
        self.assertEqual(survey_data["conditions"]["linkedFlagVariant"], "alpha")

    def test_update_survey_with_invalid_linked_flag_variant(self):
        """Test updating a survey with an invalid linkedFlagVariant"""
        # Create a multivariate feature flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="update-invalid-test-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "option_1", "rollout_percentage": 50},
                        {"key": "option_2", "rollout_percentage": 50},
                    ]
                },
            },
        )

        # Create a survey
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Update Invalid Test Survey",
            type="popover",
            questions=[{"type": "open", "question": "Initial question"}],
        )

        # Try to update survey with invalid variant
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"linked_flag_id": flag.id, "conditions": {"linkedFlagVariant": "invalid_option"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertIn("Feature flag variant 'invalid_option' does not exist", error_data["detail"])
        self.assertIn("Available variants: option_1, option_2", error_data["detail"])

    @parameterized.expand(
        [
            ("stale_variant_without_flag", False, {}, None),
            ("explicit_unlink", True, {"linked_flag_id": None}, None),
            ("partial_update_keeps_linked_flag", True, {}, "alpha"),
        ]
    )
    def test_update_survey_with_linked_flag_variant_and_no_flag_in_payload(
        self, _name: str, instance_has_flag: bool, extra_payload: dict, expected_variant: str | None
    ) -> None:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="stale-variant-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [{"key": "alpha", "rollout_percentage": 50}, {"key": "beta", "rollout_percentage": 50}]
                },
            },
        )
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Stale Variant Survey",
            type="popover",
            questions=[{"type": "open", "question": "Initial question"}],
            linked_flag=flag if instance_has_flag else None,
            conditions={"linkedFlagVariant": "alpha", "url": "https://example.com"},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={"conditions": {"linkedFlagVariant": "alpha", "url": "https://example.com"}, **extra_payload},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        conditions = response.json()["conditions"]
        self.assertEqual(conditions.get("linkedFlagVariant"), expected_variant)
        self.assertEqual(conditions["url"], "https://example.com")


class TestSurveyQuestionLabels(APIBaseTest):
    """`surveys/question_labels/` is the slim taxonomy endpoint the frontend uses to
    resolve `$survey_response_<question-id>` property keys into the actual question
    text. Regression guard: the viewset's class-level queryset pre-joins several FKs
    via `select_related`, which silently conflicts with `.only(...)` on those FK
    columns and raises `FieldError` at iteration time. These tests pin the happy
    path, the question-shape edge cases, and the team-scoping boundary so that
    conflict can't sneak back in undetected."""

    def _question_labels(self, team_id: int | None = None):
        team_id = team_id if team_id is not None else self.team.id
        return self.client.get(f"/api/projects/{team_id}/surveys/question_labels/")

    def test_returns_question_labels_for_team_surveys(self):
        # Two surveys, three questions across them — covers the iterator + index logic.
        Survey.objects.create(
            team=self.team,
            name="NPS",
            created_by=self.user,
            questions=[
                {"type": "rating", "id": "q-nps-score", "question": "How likely to recommend?"},
                {"type": "open", "id": "q-nps-followup", "question": "Why that score?"},
            ],
        )
        Survey.objects.create(
            team=self.team,
            name="Feedback",
            created_by=self.user,
            questions=[
                {"type": "open", "id": "q-feedback", "question": "Anything else?"},
            ],
        )

        response = self._question_labels()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        labels = response.json()["labels"]
        self.assertEqual(len(labels), 3)

        by_id = {entry["question_id"]: entry for entry in labels}
        self.assertEqual(by_id["q-nps-score"]["question_text"], "How likely to recommend?")
        self.assertEqual(by_id["q-nps-score"]["question_index"], 0)
        self.assertEqual(by_id["q-nps-score"]["survey_name"], "NPS")
        self.assertEqual(by_id["q-nps-followup"]["question_index"], 1)
        self.assertEqual(by_id["q-feedback"]["survey_name"], "Feedback")
        # Every entry must carry the keys the frontend resolver indexes on — guards
        # against accidental serializer field removal.
        for entry in labels:
            self.assertIn("question_id", entry)
            self.assertIn("question_text", entry)
            self.assertIn("question_index", entry)
            self.assertIn("survey_id", entry)
            self.assertIn("survey_name", entry)

    def test_skips_questions_without_ids(self):
        # `Survey.save()` auto-assigns UUIDs via `ensure_question_ids`, so under
        # normal use every question has an `id`. But manual SQL edits, legacy
        # rows pre-dating that hook, or `.update(questions=...)` bypass the
        # hook entirely. The endpoint must drop those rows rather than emit
        # entries with `question_id: null` (the frontend resolver keys on the
        # id, so a null id would mask every other row at lookup time).
        survey = Survey.objects.create(
            team=self.team,
            name="Mixed",
            created_by=self.user,
            questions=[{"type": "open", "id": "q-with-id", "question": "Has id"}],
        )
        Survey.objects.filter(pk=survey.pk).update(
            questions=[
                {"type": "open", "id": "q-with-id", "question": "Has id"},
                {"type": "open", "question": "No id"},
                {"type": "open", "id": "", "question": "Blank id"},
            ]
        )

        response = self._question_labels()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        labels = response.json()["labels"]
        self.assertEqual([entry["question_id"] for entry in labels], ["q-with-id"])

    def test_returns_empty_for_team_without_surveys(self):
        response = self._question_labels()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"labels": []})

    def test_does_not_leak_other_team_surveys(self):
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        Survey.objects.create(
            team=other_team,
            name="Other team survey",
            created_by=self.user,
            questions=[{"type": "open", "id": "q-other-team", "question": "Other team question"}],
        )
        Survey.objects.create(
            team=self.team,
            name="Mine",
            created_by=self.user,
            questions=[{"type": "open", "id": "q-mine", "question": "My question"}],
        )

        response = self._question_labels()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [entry["question_id"] for entry in response.json()["labels"]]
        self.assertEqual(ids, ["q-mine"])

    def test_runs_without_select_related_only_conflict(self):
        # Regression: the viewset's class-level queryset pre-joins `linked_flag`,
        # `linked_insight`, `targeting_flag`, `internal_targeting_flag` via
        # `select_related`. Calling `.only("id", "name", "questions")` on top of
        # that raises `FieldError: Field Survey.linked_flag cannot be both
        # deferred and traversed using select_related at the same time` the moment
        # the queryset is iterated. The previous version of this endpoint did
        # exactly that and returned 500 on every call — silently broken because
        # the frontend's kea-loaders swallows API errors. This test exists
        # specifically to fail loudly if anyone re-introduces that conflict.
        survey = Survey.objects.create(
            team=self.team,
            name="With FKs",
            created_by=self.user,
            questions=[{"type": "open", "id": "q-fk", "question": "Question with FKs attached"}],
        )
        survey.linked_flag = FeatureFlag.objects.create(team=self.team, key="linked", created_by=self.user)
        survey.targeting_flag = FeatureFlag.objects.create(team=self.team, key="targeting", created_by=self.user)
        survey.save()

        response = self._question_labels()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        labels = response.json()["labels"]
        self.assertEqual(len(labels), 1)
        self.assertEqual(labels[0]["question_id"], "q-fk")


class TestExternalSurveyValidation(APIBaseTest):
    """Test external survey specific validation logic"""

    def setUp(self):
        super().setUp()
        # Create a feature flag for testing
        self.test_flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

    def test_update_survey_to_external_with_prohibited_fields_returns_validation_error(self):
        """Test that converting survey to external_survey with prohibited fields returns validation errors"""
        # Create a regular survey
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Regular Survey",
            type="popover",
            questions=[{"type": "open", "question": "Test question"}],
        )

        # Try to update to external survey type with prohibited fields
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/",
            data={
                "type": "external_survey",
                "linked_flag_id": self.test_flag.id,
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "properties": [
                                {"key": "email", "value": "@test.com", "operator": "icontains", "type": "person"}
                            ],
                            "rollout_percentage": 50,
                        }
                    ]
                },
                "conditions": {"url": "https://different.com"},
                "appearance": {
                    "backgroundColor": "#ffffff",
                    "surveyPopupDelaySeconds": 5,
                    "submitButtonColor": "#000000",
                },
            },
            format="json",
        )

        # Should return validation error
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        error_data = response.json()

        # The first validation error that's triggered should be about one of the prohibited fields
        assert error_data["detail"] and "not allowed for external surveys" in error_data["detail"]

    def test_create_external_survey_with_prohibited_fields_returns_validation_error(self):
        """Test creating external survey with prohibited fields returns validation errors"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "External Survey with Prohibited Fields",
                "type": "external_survey",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "linked_flag_id": self.test_flag.id,
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "properties": [
                                {"key": "email", "value": "@test.com", "operator": "icontains", "type": "person"}
                            ],
                            "rollout_percentage": 50,
                        }
                    ]
                },
                "conditions": {"url": "https://example.com", "selector": ".test-button"},
                "appearance": {
                    "backgroundColor": "#ffffff",
                    "surveyPopupDelaySeconds": 3,
                    "submitButtonColor": "#ff0000",
                },
            },
            format="json",
        )

        # Should return validation error
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        error_data = response.json()

        # The first validation error should be about prohibited fields
        assert error_data["detail"] and "not allowed for external surveys" in error_data["detail"]

    def test_create_external_survey_without_prohibited_fields_succeeds(self):
        """Test creating external survey without prohibited fields succeeds"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Valid External Survey",
                "type": "external_survey",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "appearance": {
                    "backgroundColor": "#ffffff",
                    "submitButtonColor": "#ff0000",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()

        # Verify survey was created successfully
        assert response_data["name"] == "Valid External Survey"
        assert response_data["type"] == "external_survey"
        assert response_data["appearance"]["backgroundColor"] == "#ffffff"
        assert response_data["appearance"]["submitButtonColor"] == "#ff0000"

    def test_external_survey_allows_empty_conditions(self):
        """Test that external surveys allow empty/default conditions"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "External Survey with Empty Conditions",
                "type": "external_survey",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "conditions": {
                    "actions": {"values": []},
                    "events": {"values": []},
                    "deviceTypes": None,
                    "deviceTypesMatchType": None,
                    "linkedFlagVariant": None,
                    "seenSurveyWaitPeriodInDays": None,
                    "url": None,
                    "urlMatchType": None,
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()
        assert response_data["name"] == "External Survey with Empty Conditions"
        assert response_data["type"] == "external_survey"

    def test_external_survey_rejects_populated_conditions(self):
        """Test that external surveys reject conditions with actual values"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "External Survey with Populated Conditions",
                "type": "external_survey",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "conditions": {
                    "url": "https://example.com",
                    "actions": {"values": [{"id": "123"}]},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        error_data = response.json()
        # Should have a conditions validation error listing the specific prohibited fields
        assert error_data["detail"] and "condition fields are not allowed for external surveys" in error_data["detail"]
        assert "url" in error_data["detail"]
        assert "actions" in error_data["detail"]

    def test_non_external_survey_preserves_fields(self):
        """Test that non-external surveys preserve all fields normally"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Regular Survey Test",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "linked_flag_id": self.test_flag.id,
                "conditions": {"url": "https://example.com"},
                "appearance": {
                    "backgroundColor": "#ffffff",
                    "surveyPopupDelaySeconds": 5,
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()

        # Verify fields are preserved for non-external surveys
        assert response_data["conditions"]["url"] == "https://example.com"
        assert response_data["linked_flag"]["id"] == self.test_flag.id
        assert response_data["appearance"]["surveyPopupDelaySeconds"] == 5


@pytest.mark.parametrize(
    "test_input,expected",
    [
        (
            """
        <div style="display: flex; justify-content: center;">
                <div style="flex: 1;">
                    <img src="https://www.gardenhealth.com/wp-content/uploads/2019/09/hedgehog_octobergardeningjobs-768x768.webp" alt="Your Image" style="max-width: 100%; height: auto;   opacity: 1;">
                </div>
                <div style="flex: 3; padding:10px;">
                    <p>Help us stay sharp.</p>
        </div>
      """,
            """
        <div style="display: flex; justify-content: center;">
                <div style="flex: 1;">
                    <img src="https://www.gardenhealth.com/wp-content/uploads/2019/09/hedgehog_octobergardeningjobs-768x768.webp" alt="Your Image" style="max-width: 100%; height: auto;   opacity: 1;">
                </div>
                <div style="flex: 3; padding:10px;">
                    <p>Help us stay sharp.</p>
                </div>
        </div>""",
        ),
        (""" """, """ """),
    ],
)
def test_nh3_clean_configuration(test_input, expected):
    assert nh3_clean_with_allow_list(test_input).replace(" ", "") == expected.replace(" ", "")


class TestSurveyBulkDuplication(APIBaseTest):
    """Test bulk survey duplication endpoint"""

    def setUp(self):
        super().setUp()
        # Create additional teams in the same organization
        self.team2 = Team.objects.create(organization=self.organization, name="Team 2")
        self.team3 = Team.objects.create(organization=self.organization, name="Team 3")

        # Create a survey to duplicate
        self.source_survey = Survey.objects.create(
            team=self.team,
            name="Source Survey",
            description="A survey to be duplicated",
            type="popover",
            questions=[
                {"id": str(uuid.uuid4()), "type": "open", "question": "What do you think?"},
                {"id": str(uuid.uuid4()), "type": "rating", "question": "Rate us", "scale": 5},
            ],
            created_by=self.user,
        )

    def test_bulk_duplicate_to_multiple_projects(self):
        """Test successful bulk duplication to multiple projects"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id, self.team3.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()

        # Check response structure
        assert "created_surveys" in response_data
        assert "count" in response_data
        assert response_data["count"] == 2
        assert len(response_data["created_surveys"]) == 2

        # Verify surveys were created in target teams
        team2_survey = Survey.objects.get(team=self.team2)
        team3_survey = Survey.objects.get(team=self.team3)

        # Check that surveys have the correct names (with timestamp)
        assert "Source Survey (duplicated at" in team2_survey.name
        assert "Source Survey (duplicated at" in team3_survey.name

        # Verify survey content was copied correctly
        assert team2_survey.questions is not None
        assert len(team2_survey.questions) == 2
        assert team2_survey.questions[0]["type"] == "open"
        assert team2_survey.questions[1]["type"] == "rating"
        assert team2_survey.description == "A survey to be duplicated"
        assert team2_survey.type == "popover"

        # Verify surveys are created as drafts
        assert team2_survey.start_date is None
        assert team3_survey.start_date is None
        assert team2_survey.archived is False
        assert team3_survey.archived is False

    def test_bulk_duplicate_to_single_project(self):
        """Test bulk duplication works with a single target project"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        response_data = response.json()
        assert response_data["count"] == 1
        assert Survey.objects.filter(team=self.team2).count() == 1

    def test_bulk_duplicate_with_empty_team_ids(self):
        """Test that empty target_team_ids returns validation error"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": []},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "target_team_ids must be a non-empty list" in str(response.json())

    def test_bulk_duplicate_with_missing_team_ids(self):
        """Test that missing target_team_ids returns validation error"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_bulk_duplicate_with_nonexistent_team(self):
        """Test that nonexistent team IDs return validation error"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id, 99999]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in str(response.json()).lower()

    def test_bulk_duplicate_with_team_from_different_org(self):
        """Test that teams from different organizations are rejected"""
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id, other_team.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in str(response.json()).lower()

    @parameterized.expand([("private_project", "project"), ("no_survey_access", "survey")])
    def test_bulk_duplicate_requires_access_to_every_target(self, _name: str, resource: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team3,
            resource=resource,
            resource_id=str(self.team3.id) if resource == "project" else None,
            access_level="none",
        )
        member = self._create_user("duplicate-member@posthog.com", level=OrganizationMembership.Level.MEMBER)
        self.client.force_login(member)

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id, self.team3.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert not Survey.objects.filter(team__in=[self.team2, self.team3]).exists()

    @parameterized.expand([("private_project", True, 403, 0), ("open_project", False, 201, 1)])
    def test_bulk_duplicate_resolves_an_environment_to_its_project(
        self, _name: str, project_private: bool, expected_status: int, expected_project_surveys: int
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        environment = Team.objects.create(organization=self.organization, name="Team 3 env", parent_team=self.team3)
        if project_private:
            AccessControl.objects.create(
                team=self.team3, resource="project", resource_id=str(self.team3.id), access_level="none"
            )
        member = self._create_user("duplicate-env-member@posthog.com", level=OrganizationMembership.Level.MEMBER)
        self.client.force_login(member)

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [environment.id]},
            format="json",
        )

        assert response.status_code == expected_status, response.content
        assert Survey.objects.filter(team=self.team3).count() == expected_project_surveys
        assert not Survey.objects.filter(team=environment).exists()

    def test_bulk_duplicate_rejects_key_not_scoped_to_target(self) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="source-project-only",
            secure_value=hash_key_value(token),
            scopes=["survey:write"],
            scoped_teams=[self.team.id],
        )
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
            headers={"authorization": f"Bearer {token}"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert not Survey.objects.filter(team=self.team2).exists()

    def test_bulk_duplicate_only_targets_projects_in_the_source_organization(self) -> None:
        # bootstrap makes the new organization the user's current one, so it differs from the source organization
        _, _, other_org_team = Organization.objects.bootstrap(self.user)
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="source-org-only",
            secure_value=hash_key_value(token),
            scopes=["survey:write"],
            scoped_organizations=[str(self.organization.id)],
        )
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [other_org_team.id]},
            format="json",
            headers={"authorization": f"Bearer {token}"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not Survey.objects.filter(team=other_org_team).exists()

    def test_bulk_duplicate_multiple_times_to_same_team(self):
        """Test that multiple duplications to the same team create surveys with different timestamps"""
        with time_machine.travel("2024-01-01 00:00:00", tick=False) as frozen_time:
            # Create first duplicate
            response1 = self.client.post(
                f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
                data={"target_team_ids": [self.team2.id]},
                format="json",
            )
            assert response1.status_code == status.HTTP_201_CREATED

            # Advance the clock so the second duplicate's name timestamp differs (the
            # duplicate name embeds datetime.now() at second precision)
            frozen_time.shift(timedelta(seconds=1))

            # Try to create another duplicate (should succeed because timestamp is different)
            response2 = self.client.post(
                f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
                data={"target_team_ids": [self.team2.id]},
                format="json",
            )
            assert response2.status_code == status.HTTP_201_CREATED

        # Verify two surveys exist with different names
        team2_surveys = Survey.objects.filter(team=self.team2).order_by("created_at")
        assert team2_surveys.count() == 2
        assert team2_surveys[0].name != team2_surveys[1].name

    def test_bulk_duplicate_does_not_copy_project_specific_fields(self):
        """Test that project-specific fields like flags and actions are not copied"""
        # Create a survey with linked flag, targeting, and conditions
        flag = FeatureFlag.objects.create(
            team=self.team,
            name="Test Flag",
            key="test-flag",
            created_by=self.user,
        )

        action = create_action(
            team=self.team,
            name="Test Action",
        )

        survey_with_specifics = Survey.objects.create(
            team=self.team,
            name="Survey with Project Specifics",
            type="popover",
            questions=[{"type": "open", "question": "Test?"}],
            linked_flag=flag,
            conditions={
                "url": "https://example.com",
                "linkedFlagVariant": "test-variant",
                "actions": {"values": [{"id": action.id}]},
                "events": {"values": [{"name": "test_event"}]},
            },
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{survey_with_specifics.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED

        # Verify the duplicated survey does NOT have project-specific fields
        duplicated = Survey.objects.get(team=self.team2)

        # Linked flag should NOT be copied
        assert duplicated.linked_flag is None
        assert duplicated.targeting_flag is None

        # Project-specific condition fields should NOT be copied
        assert duplicated.conditions is not None
        assert "linkedFlagVariant" not in duplicated.conditions
        assert "actions" not in duplicated.conditions
        assert "events" not in duplicated.conditions

        # Generic condition fields SHOULD be copied
        assert duplicated.conditions.get("url") == "https://example.com"

    @parameterized.expand(
        [
            ("once_with_stale_iterations", Survey.Schedule.ONCE, None, None),
            ("recurring", Survey.Schedule.RECURRING, 3, 30),
        ]
    )
    def test_bulk_duplicate_reconciles_schedule_with_iteration_fields(
        self, _name: str, schedule: str, expected_count: Optional[int], expected_frequency: Optional[int]
    ) -> None:
        source = Survey.objects.create(
            team=self.team,
            name=f"Source {schedule}",
            type="popover",
            questions=[{"type": "open", "question": "Test?"}],
            schedule=schedule,
            iteration_count=3,
            iteration_frequency_days=30,
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{source.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        duplicated = Survey.objects.get(team=self.team2)
        assert duplicated.schedule == schedule
        assert duplicated.iteration_count == expected_count
        assert duplicated.iteration_frequency_days == expected_frequency

    @parameterized.expand(
        [
            (
                "standard_keys",
                {"fr": {"name": "Sondage"}, "es-MX": {"name": "Encuesta"}},
                {"fr": {"question": "Qu'en pensez-vous?"}},
            ),
            # Legacy keys predate language-code validation and only survive edits via grandfathering, which
            # keys off an existing instance. Duplication is a create, so routing these through the serializer
            # would reject "english" as an invalid code and 400 the whole batch.
            (
                "legacy_keys",
                {"english": {"name": "Survey"}},
                {"english": {"question": "What do you think?"}},
            ),
        ]
    )
    def test_bulk_duplicate_copies_translations(
        self, _name: str, survey_translations: dict, question_translations: dict
    ) -> None:
        translated_survey = Survey.objects.create(
            team=self.team,
            name="Translated Survey",
            type="popover",
            questions=[
                {"type": "open", "question": "What do you think?", "translations": question_translations},
                {"type": "open", "question": "Any other feedback?"},
            ],
            base_language="en-GB",
            translations=survey_translations,
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{translated_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED

        duplicated = Survey.objects.get(team=self.team2)
        assert duplicated.base_language == "en-GB"
        assert duplicated.translations == survey_translations
        assert duplicated.questions is not None
        # Per-question translations are restored onto the right question, and questions without any are untouched.
        assert duplicated.questions[0]["translations"] == question_translations
        assert "translations" not in duplicated.questions[1]

    def test_bulk_duplicate_copies_question_translation_matching_default_base_language(self) -> None:
        # A non-English base language with an "en" question translation is valid at the source, but the create
        # serializer resolves base_language to the default "en" and would reject "en" as colliding with it.
        translated_survey = Survey.objects.create(
            team=self.team,
            name="French Survey",
            type="popover",
            questions=[
                {
                    "type": "open",
                    "question": "Qu'en pensez-vous?",
                    "translations": {"en": {"question": "What do you think?"}},
                }
            ],
            base_language="fr",
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{translated_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED

        duplicated = Survey.objects.get(team=self.team2)
        assert duplicated.base_language == "fr"
        assert duplicated.questions is not None
        assert duplicated.questions[0]["translations"] == {"en": {"question": "What do you think?"}}

    def test_bulk_duplicate_transaction_rollback_on_error(self):
        """Test that all duplications are rolled back if one fails"""
        # Create a survey with the same name in team2 to cause a conflict
        Survey.objects.create(
            team=self.team2,
            name=f"{self.source_survey.name} (duplicated at 2025-01-20 12:00:00)",
            type="popover",
            questions=[{"type": "open", "question": "Existing"}],
            created_by=self.user,
        )

        # This might succeed or fail depending on timestamp collision
        # The important thing is that if it fails, it should fail atomically
        initial_team2_count = Survey.objects.filter(team=self.team2).count()
        initial_team3_count = Survey.objects.filter(team=self.team3).count()

        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id, self.team3.id]},
            format="json",
        )

        # Regardless of success or failure, counts should be consistent
        if response.status_code != status.HTTP_201_CREATED:
            # If it failed, no surveys should have been created
            assert Survey.objects.filter(team=self.team2).count() == initial_team2_count
            assert Survey.objects.filter(team=self.team3).count() == initial_team3_count

    def test_bulk_duplicate_nonexistent_survey(self):
        """Test that duplicating a nonexistent survey returns 404"""
        fake_uuid = uuid.uuid4()
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{fake_uuid}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_bulk_duplicate_preserves_question_ids(self):
        """Test that question IDs are reset (set to None) in duplicated surveys"""
        response = self.client.post(
            f"/api/projects/{self.team.project_id}/surveys/{self.source_survey.id}/duplicate_to_projects/",
            data={"target_team_ids": [self.team2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED

        duplicated = Survey.objects.get(team=self.team2)
        # New questions should have new IDs, not the same as the source
        assert self.source_survey.questions is not None
        assert duplicated.questions is not None
        source_question_ids = [q.get("id") for q in self.source_survey.questions]
        duplicated_question_ids = [q.get("id") for q in duplicated.questions]

        # IDs should exist but be different
        assert all(qid is not None for qid in duplicated_question_ids)
        assert duplicated_question_ids != source_question_ids


class TestSurveyResponseArchive(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            questions=[{"type": "open", "question": "What do you think?"}],
        )
        self.response_uuid = str(uuid.uuid4())

    def _assert_survey_activity(self, expected):
        activity = self.client.get(f"/api/projects/{self.team.id}/surveys/activity").json()
        results = activity["results"]
        for item in results:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)
        self.assertEqual(results, expected)

    @time_machine.travel("2024-05-01 12:00:00", tick=False)
    def test_archive_response(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/{self.response_uuid}/archive"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify archive record was created
        archive = SurveyResponseArchive.objects.filter(
            team=self.team, survey=self.survey, response_uuid=self.response_uuid
        ).first()
        self.assertIsNotNone(archive)
        assert archive is not None  # for mypy
        self.assertEqual(str(archive.response_uuid), self.response_uuid)

        # Verify activity log
        self._assert_survey_activity(
            [
                {
                    "user": {"first_name": self.user.first_name, "email": self.user.email},
                    "activity": "response_archived",
                    "scope": "Survey",
                    "item_id": str(self.survey.id),
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": f"Response {self.response_uuid}",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": "2024-05-01T12:00:00Z",
                }
            ]
        )

    def test_archive_response_idempotent(self):
        # Archive once
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/{self.response_uuid}/archive"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        initial_count = SurveyResponseArchive.objects.count()

        # Archive again - should not error
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/{self.response_uuid}/archive"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should still have only one record
        self.assertEqual(SurveyResponseArchive.objects.count(), initial_count)

    @time_machine.travel("2024-05-01 12:00:00", tick=False)
    def test_unarchive_response(self):
        # First archive it
        SurveyResponseArchive.objects.create(team=self.team, survey=self.survey, response_uuid=self.response_uuid)

        # Then unarchive
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/{self.response_uuid}/unarchive"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify archive record was deleted
        archive_exists = SurveyResponseArchive.objects.filter(
            team=self.team, survey=self.survey, response_uuid=self.response_uuid
        ).exists()
        self.assertFalse(archive_exists)

        # Verify activity log
        self._assert_survey_activity(
            [
                {
                    "user": {"first_name": self.user.first_name, "email": self.user.email},
                    "activity": "response_unarchived",
                    "scope": "Survey",
                    "item_id": str(self.survey.id),
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": f"Response {self.response_uuid}",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": "2024-05-01T12:00:00Z",
                }
            ]
        )

    def test_unarchive_nonexistent_response(self):
        # Unarchive a response that was never archived
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/{self.response_uuid}/unarchive"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_archive_invalid_uuid_format(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/not-a-uuid/archive"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "Invalid UUID format")

    def test_unarchive_invalid_uuid_format(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/not-a-uuid/unarchive"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "Invalid UUID format")

    def test_archive_response_cross_team_isolation(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_survey = Survey.objects.create(
            team=other_team,
            name="Other Team Survey",
            type="popover",
            questions=[{"type": "open", "question": "What?"}],
        )

        # Try to archive a response for another team's survey
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{other_survey.id}/responses/{self.response_uuid}/archive"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_archived_response_uuids_empty(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/archived-response-uuids")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [])

    def test_get_archived_response_uuids(self):
        uuid1 = str(uuid.uuid4())
        uuid2 = str(uuid.uuid4())
        uuid3 = str(uuid.uuid4())

        # Archive responses for this survey
        SurveyResponseArchive.objects.create(team=self.team, survey=self.survey, response_uuid=uuid1)
        SurveyResponseArchive.objects.create(team=self.team, survey=self.survey, response_uuid=uuid2)

        # Archive response for a different survey (should not be included)
        other_survey = Survey.objects.create(
            team=self.team, name="Other Survey", type="popover", questions=[{"type": "open", "question": "?"}]
        )
        SurveyResponseArchive.objects.create(team=self.team, survey=other_survey, response_uuid=uuid3)

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/archived-response-uuids")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        uuids = response.json()
        self.assertEqual(len(uuids), 2)
        self.assertIn(uuid1, uuids)
        self.assertIn(uuid2, uuids)
        self.assertNotIn(uuid3, uuids)


class TestSurveyResponsesList(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.question_id_text = str(uuid.uuid4())
        self.question_id_rating = str(uuid.uuid4())
        self.survey = Survey.objects.create(
            team=self.team,
            name="NPS",
            type="popover",
            questions=[
                {"id": self.question_id_rating, "type": "rating", "question": "How likely are you to recommend us?"},
                {"id": self.question_id_text, "type": "open", "question": "Why?"},
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )
        self.url = f"/api/projects/{self.team.id}/surveys/{self.survey.id}/responses/"

    def _create_response_event(self, distinct_id, timestamp, rating, text, submission_id=None, event_uuid=None):
        properties: dict[str, Any] = {
            "$survey_id": str(self.survey.id),
            f"$survey_response_{self.question_id_rating}": rating,
            f"$survey_response_{self.question_id_text}": text,
            "$session_id": "sess-1",
            "$device_type": "Mobile",
            "$geoip_country_code": "US",
        }
        if submission_id:
            properties["$survey_submission_id"] = submission_id
        kwargs = {
            "team": self.team,
            "event": "survey sent",
            "distinct_id": distinct_id,
            "timestamp": timestamp,
            "properties": properties,
        }
        if event_uuid:
            kwargs["event_uuid"] = event_uuid
        _create_event(**kwargs)

    def test_nonexistent_survey_returns_404(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{uuid.uuid4()}/responses/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_empty_results_when_no_events(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["results"], [])
        self.assertFalse(data["has_more"])
        self.assertEqual(data["limit"], 100)
        self.assertEqual(data["offset"], 0)

    def test_returns_rows_with_resolved_question_text(self):
        person = create_person(team=self.team, distinct_ids=["user-1"])
        self._create_response_event("user-1", "2024-06-10 09:05:00", "9", "Loved the UX")
        flush_persons_and_events()

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        row = data["results"][0]
        self.assertEqual(row["distinct_id"], "user-1")
        self.assertEqual(row["session_id"], "sess-1")
        self.assertEqual(row["extra"]["device_type"], "Mobile")
        self.assertEqual(row["extra"]["geoip_country_code"], "US")
        # Question text is resolved, not opaque $survey_response_<id>
        answers_by_id = {a["question_id"]: a for a in row["answers"]}
        self.assertEqual(answers_by_id[self.question_id_rating]["question_text"], "How likely are you to recommend us?")
        self.assertEqual(answers_by_id[self.question_id_rating]["answer"], "9")
        self.assertEqual(answers_by_id[self.question_id_text]["question_text"], "Why?")
        self.assertEqual(answers_by_id[self.question_id_text]["answer"], "Loved the UX")
        # Person properties off by default
        # Person properties intentionally not exposed on this endpoint — agents should call
        # persons-get with the row's distinct_id to fetch person data under the right scope.
        self.assertNotIn("person_properties", row)
        assert person  # silence unused

    def test_score_lte_filters_detractors(self):
        create_person(team=self.team, distinct_ids=["detractor"])
        create_person(team=self.team, distinct_ids=["promoter"])
        self._create_response_event("detractor", "2024-06-10 09:05:00", "3", "Frustrating")
        self._create_response_event("promoter", "2024-06-10 09:06:00", "10", "Amazing")
        flush_persons_and_events()

        response = self.client.get(self.url, {"question_id": self.question_id_rating, "score_lte": "6"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["distinct_id"], "detractor")
        # When question_id is set, only that question's answer is returned per row
        self.assertEqual(len(data["results"][0]["answers"]), 1)
        self.assertEqual(data["results"][0]["answers"][0]["question_id"], self.question_id_rating)

    def test_score_filter_without_question_id_returns_400(self):
        response = self.client.get(self.url, {"score_lte": "6"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_pagination_has_more(self):
        create_person(team=self.team, distinct_ids=["u-1"])
        create_person(team=self.team, distinct_ids=["u-2"])
        create_person(team=self.team, distinct_ids=["u-3"])
        self._create_response_event("u-1", "2024-06-10 09:01:00", "8", "a")
        self._create_response_event("u-2", "2024-06-10 09:02:00", "8", "b")
        self._create_response_event("u-3", "2024-06-10 09:03:00", "8", "c")
        flush_persons_and_events()

        response = self.client.get(self.url, {"limit": "2"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 2)
        self.assertTrue(data["has_more"])
        self.assertIsNone(data["previous"])

        response2 = self.client.get(data["next"])
        data2 = response2.json()
        self.assertEqual(len(data2["results"]), 1)
        self.assertNotIn(data2["results"][0]["uuid"], [row["uuid"] for row in data["results"]])
        self.assertFalse(data2["has_more"])
        self.assertIsNone(data2["next"])

    def test_since_filter(self):
        create_person(team=self.team, distinct_ids=["old"])
        create_person(team=self.team, distinct_ids=["new"])
        self._create_response_event("old", "2024-06-01 09:00:00", "8", "old")
        self._create_response_event("new", "2024-06-15 09:00:00", "8", "new")
        flush_persons_and_events()

        response = self.client.get(self.url, {"since": "2024-06-10T00:00:00Z"})
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["distinct_id"], "new")

    @parameterized.expand([("survey sent",), ("survey dismissed",), ("survey abandoned",)])
    def test_merges_answers_split_across_submission_events(self, last_event: str):
        create_person(team=self.team, distinct_ids=["split"])
        submission_id = str(uuid.uuid4())
        # Event 1 (not completed): rating only.
        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id="split",
            timestamp="2024-06-10 09:05:00",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.question_id_rating}": "3",
                "$survey_completed": "false",
            },
        )
        # Event 2: free text only — the rating is NOT repeated here.
        _create_event(
            team=self.team,
            event=last_event,
            distinct_id="split",
            timestamp="2024-06-10 09:05:30",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.question_id_text}": "Because reasons",
                "$survey_completed": last_event == "survey sent",
                "$survey_partially_completed": last_event != "survey sent",
            },
        )
        flush_persons_and_events()

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # One merged submission, carrying both answers.
        self.assertEqual(len(data["results"]), 1)
        answers_by_id = {a["question_id"]: a["answer"] for a in data["results"][0]["answers"]}
        self.assertEqual(answers_by_id[self.question_id_rating], "3")
        self.assertEqual(answers_by_id[self.question_id_text], "Because reasons")

    def test_score_filter_uses_merged_rating(self):
        """score_lte should match on the merged rating even when it lives on a non-final event."""
        create_person(team=self.team, distinct_ids=["split"])
        submission_id = str(uuid.uuid4())
        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id="split",
            timestamp="2024-06-10 09:05:00",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.question_id_rating}": "2",
                "$survey_completed": "false",
            },
        )
        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id="split",
            timestamp="2024-06-10 09:05:30",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.question_id_text}": "Frustrating",
                "$survey_completed": "true",
            },
        )
        flush_persons_and_events()

        response = self.client.get(self.url, {"question_id": self.question_id_rating, "score_lte": "6"})
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["answers"][0]["answer"], "2")

    def test_exclude_archived(self):
        create_person(team=self.team, distinct_ids=["kept"])
        create_person(team=self.team, distinct_ids=["archived"])
        archived_uuid = str(uuid.uuid4())
        self._create_response_event("kept", "2024-06-10 09:05:00", "8", "kept")
        self._create_response_event("archived", "2024-06-10 09:06:00", "3", "archived", event_uuid=archived_uuid)
        SurveyResponseArchive.objects.create(team=self.team, survey=self.survey, response_uuid=archived_uuid)
        flush_persons_and_events()

        response = self.client.get(self.url, {"exclude_archived": "true"})
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["distinct_id"], "kept")


class TestSurveySummarizeDispatchesToHeadline(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.survey = Survey.objects.create(
            team=self.team,
            name="Test",
            type="popover",
            questions=[{"id": "q1", "type": "open", "question": "Why?"}],
        )

    @patch("products.surveys.backend.api.survey.generate_survey_headline")
    def test_summarize_with_no_question_delegates_to_headline(self, mock_headline):
        mock_headline.return_value = {"headline": "Users love it", "responses_sampled": 12, "has_more": False}
        self.team.organization.is_ai_data_processing_approved = True
        self.team.organization.save()

        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/summarize_responses/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["headline"], "Users love it")
        self.assertEqual(data["responses_sampled"], 12)
        mock_headline.assert_called_once()


class TestSurveySummarizeByQuestionId(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.survey = Survey.objects.create(
            team=self.team,
            name="Test",
            type="popover",
            questions=[
                {"id": "q0", "type": "rating", "question": "How likely are you to recommend us?"},
                {"id": "q1", "type": "open", "question": "Why?"},
            ],
        )
        self.team.organization.is_ai_data_processing_approved = True
        self.team.organization.save()

    @parameterized.expand(
        [
            # index 0 is falsy — guard against `if not question_index` style regressions
            ("first_question", "q0", 0),
            ("second_question", "q1", 1),
        ]
    )
    @override_settings(GEMINI_API_KEY="test-key")
    @patch("products.surveys.backend.api.survey.is_cloud", return_value=True)
    @patch("products.surveys.backend.api.survey.get_archived_response_uuids", return_value=set())
    @patch("products.surveys.backend.api.survey.format_as_markdown", return_value="summary")
    @patch("products.surveys.backend.api.survey.summarize_responses")
    @patch("products.surveys.backend.api.survey.fetch_responses", return_value=["because it's great"])
    def test_summarize_by_question_id_backfills_index(
        self, _name, question_id, expected_index, mock_fetch, mock_summarize, _mock_format, _mock_archived, _mock_cloud
    ):
        mock_summarize.return_value = MagicMock(summary="summary", trace_id="trace-123")

        # Request a per-question summary by question_id only (no question_index) — the path that
        # previously passed question_index=None into getSurveyResponse() and 500'd.
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/summarize_responses/?question_id={question_id}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The index must be resolved from the question_id so the index-based response key fallback
        # works and the HogQL function receives a valid integer.
        self.assertEqual(mock_fetch.call_args.kwargs["question_index"], expected_index)
        self.assertEqual(mock_fetch.call_args.kwargs["question_id"], question_id)


class TestSurveyLifecycleActions(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.survey = Survey.objects.create(
            team=self.team,
            name="Lifecycle",
            type="popover",
            questions=[{"type": "open", "question": "Q?"}],
        )

    def test_launch_sets_start_date(self):
        self.assertIsNone(self.survey.start_date)
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.survey.refresh_from_db()
        self.assertIsNotNone(self.survey.start_date)
        # Verify the response includes the updated start_date
        self.assertIsNotNone(response.json()["start_date"])

    def test_launch_persists_the_iteration_schedule_of_a_recurring_survey(self):
        self.survey.iteration_count = 2
        self.survey.iteration_frequency_days = 30
        self.survey.save()

        self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")

        self.survey.refresh_from_db()
        self.assertEqual(self.survey.current_iteration, 1)
        self.assertEqual(self.survey.current_iteration_start_date, self.survey.start_date)
        self.assertEqual(len(self.survey.iteration_start_dates or []), 2)

    def test_launch_is_idempotent_when_already_launched(self):
        original_start = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.start_date = original_start
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.survey.refresh_from_db()
        # start_date should not have moved
        self.assertEqual(self.survey.start_date, original_start)

    def test_stop_sets_end_date(self):
        self.survey.start_date = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stop/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.survey.refresh_from_db()
        self.assertIsNotNone(self.survey.end_date)

    def test_launch_rejects_archived_survey(self):
        self.survey.archived = True
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_launch_rejects_ended_survey(self):
        self.survey.start_date = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.end_date = datetime(2024, 2, 1, tzinfo=UTC)
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_stop_rejects_archived_survey(self):
        self.survey.archived = True
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stop/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_stop_is_idempotent_when_already_stopped(self):
        original_end = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.start_date = datetime(2023, 12, 1, tzinfo=UTC)
        self.survey.end_date = original_end
        self.survey.save()
        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stop/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.end_date, original_end)

    def test_repeated_launch_activates_flags_left_inactive_on_a_running_survey(self):
        original_start = datetime(2024, 1, 1, tzinfo=UTC)
        targeting_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-repeat", created_by=self.user, active=False
        )
        internal_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-repeat-custom", created_by=self.user, active=False
        )
        self.survey.start_date = original_start
        self.survey.targeting_flag = targeting_flag
        self.survey.internal_targeting_flag = internal_flag
        self.survey.save()

        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        targeting_flag.refresh_from_db()
        internal_flag.refresh_from_db()
        self.survey.refresh_from_db()
        self.assertTrue(targeting_flag.active)
        self.assertTrue(internal_flag.active)
        self.assertEqual(self.survey.start_date, original_start)
        self.assertTrue(response.json()["internal_targeting_flag"]["active"])

    @parameterized.expand([("launch",), ("patch_start",)])
    def test_starting_leaves_an_archived_survey_flag_disabled(self, via: str):
        internal_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-archived-custom", created_by=self.user, active=False, archived=True
        )
        self.survey.internal_targeting_flag = internal_flag
        self.survey.save()
        url = f"/api/projects/{self.team.id}/surveys/{self.survey.id}/"

        if via == "launch":
            response = self.client.post(f"{url}launch/")
        else:
            response = self.client.patch(
                url, data={"start_date": datetime.now(UTC) - timedelta(hours=1)}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        internal_flag.refresh_from_db()
        self.assertFalse(internal_flag.active)

    def test_creating_a_running_survey_activates_its_targeting_flag(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Running at creation",
                "type": "popover",
                "start_date": datetime.now(UTC) - timedelta(hours=1),
                "questions": [{"type": "open", "question": "Q?"}],
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "properties": [{"key": "plan", "value": ["pro"], "operator": "exact", "type": "person"}],
                            "rollout_percentage": None,
                        }
                    ]
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertTrue(FeatureFlag.objects.get(id=response.json()["targeting_flag"]["id"]).active)

    def test_launch_attributes_the_flag_change_to_the_launching_user(self):
        other_user = User.objects.create_and_join(self.organization, "flag-editor@example.com", None)
        targeting_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-attribution", created_by=other_user, active=False
        )
        targeting_flag.last_modified_by = other_user
        targeting_flag.save()
        self.survey.targeting_flag = targeting_flag
        self.survey.save()

        self.client.post(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/launch/")

        activation = ActivityLog.objects.filter(scope="FeatureFlag", item_id=str(targeting_flag.id)).latest(
            "created_at"
        )
        self.assertEqual(activation.user, self.user)

    def test_flag_sync_follows_a_lifecycle_change_committed_after_the_survey_loaded(self):
        targeting_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-concurrent-stop", created_by=self.user, active=True
        )
        self.survey.start_date = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.targeting_flag = targeting_flag
        self.survey.save()
        stale_survey = Survey.objects.select_related("targeting_flag").get(id=self.survey.id)
        Survey.objects.filter(id=self.survey.id).update(end_date=datetime(2024, 2, 1, tzinfo=UTC))

        sync_survey_flags_active_state(stale_survey, self.user, request=None)

        targeting_flag.refresh_from_db()
        self.assertFalse(targeting_flag.active)

    def test_flag_sync_keeps_filters_written_after_the_flags_loaded(self):
        targeting_flag = FeatureFlag.objects.create(
            team=self.team, key="survey-targeting-stale", created_by=self.user, active=False
        )
        self.survey.start_date = datetime(2024, 1, 1, tzinfo=UTC)
        self.survey.targeting_flag = targeting_flag
        self.survey.save()
        survey = Survey.objects.select_related("targeting_flag").get(id=self.survey.id)
        edited_filters = {"groups": [{"properties": [], "rollout_percentage": 50}]}
        FeatureFlag.objects.filter(id=targeting_flag.id).update(filters=edited_filters)

        sync_survey_flags_active_state(survey, self.user, request=None)

        targeting_flag.refresh_from_db()
        self.assertTrue(targeting_flag.active)
        self.assertEqual(targeting_flag.filters, edited_filters)
        assert survey.targeting_flag is not None
        self.assertTrue(survey.targeting_flag.active)
        logged = ActivityLog.objects.filter(scope="FeatureFlag", item_id=str(targeting_flag.id)).latest("created_at")
        assert logged.detail is not None
        logged_fields = {change["field"] for change in logged.detail["changes"]}
        self.assertIn("active", logged_fields)
        self.assertNotIn("filters", logged_fields)


class TestSurveyFlagWritesUnderApprovalPolicies(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Survey under approval policies",
                "type": "popover",
                "questions": [{"type": "open", "question": "What do you think?"}],
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "properties": [
                                {"key": "email", "value": "@example.com", "operator": "icontains", "type": "person"}
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        self.survey = Survey.objects.get(id=response.json()["id"])

    def _create_policy(self, action_key: str, bypass_org_membership_levels: list[int] | None = None) -> None:
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key=action_key,
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id], "roles": []},
            allow_self_approve=True,
            bypass_org_membership_levels=bypass_org_membership_levels or [],
            created_by=self.user,
        )

    def _flag_states(self) -> tuple[bool, bool]:
        self.survey.refresh_from_db()
        assert self.survey.targeting_flag is not None
        assert self.survey.internal_targeting_flag is not None
        return self.survey.targeting_flag.active, self.survey.internal_targeting_flag.active

    @parameterized.expand(
        [
            (action_key, via)
            for action_key in ("feature_flag.enable", "feature_flag.disable", "feature_flag.update")
            for via in ("patch", "lifecycle_endpoint")
        ]
    )
    def test_start_and_stop_mirror_flag_state_without_a_change_request(self, action_key: str, via: str) -> None:
        self._create_policy(action_key)
        url = f"/api/projects/{self.team.id}/surveys/{self.survey.id}/"

        if via == "patch":
            response = self.client.patch(url, data={"start_date": datetime.now(UTC) - timedelta(days=1)}, format="json")
        else:
            response = self.client.post(f"{url}launch/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._flag_states() == (True, True)

        if via == "patch":
            response = self.client.patch(url, data={"end_date": datetime.now(UTC) - timedelta(hours=1)}, format="json")
        else:
            response = self.client.post(f"{url}stop/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._flag_states() == (False, False)

        assert not ChangeRequest.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("enable_policy_refuses_launch", "feature_flag.enable", False, "launch", status.HTTP_403_FORBIDDEN),
            ("disable_policy_refuses_stop", "feature_flag.disable", True, "stop", status.HTTP_403_FORBIDDEN),
            ("update_policy_allows_launch", "feature_flag.update", False, "launch", status.HTTP_200_OK),
        ]
    )
    def test_start_and_stop_do_not_toggle_an_attached_flag_that_needs_approval(
        self, _name: str, action_key: str, running: bool, action: str, expected_status: int
    ) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="checkout-redesign", active=running)
        data: dict = {
            "name": "Survey with an attached flag",
            "type": "popover",
            "questions": [{"type": "open", "question": "Q?"}],
            "targeting_flag_id": flag.id,
        }
        if running:
            data["start_date"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        created = self.client.post(f"/api/projects/{self.team.id}/surveys/", data=data, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        self._create_policy(action_key)

        response = self.client.post(f"/api/projects/{self.team.id}/surveys/{created.json()['id']}/{action}/")

        assert response.status_code == expected_status, response.json()
        refused = expected_status == status.HTTP_403_FORBIDDEN
        flag.refresh_from_db()
        assert flag.active == (running if refused else not running)
        survey = Survey.objects.get(id=created.json()["id"])
        assert (survey.start_date is not None, survey.end_date is not None) == (
            (running, False) if refused else (True, False)
        )
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("scoped_by_owner", True, False, True, status.HTTP_201_CREATED),
            ("flag_policies_cover_every_flag", False, False, True, status.HTTP_400_BAD_REQUEST),
            ("flag_policies_cover_every_flag_but_the_user_bypasses", False, True, True, status.HTTP_201_CREATED),
            ("internal_flag_refused_after_the_row_is_saved", False, False, False, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_create_mints_its_flags_without_a_change_request(
        self, _name: str, scoped_by_owner: bool, user_bypasses: bool, with_targeting: bool, expected_status: int
    ) -> None:
        self._create_policy(
            "feature_flag.update",
            bypass_org_membership_levels=[self.organization_membership.level] if user_bypasses else None,
        )
        surveys_before = Survey.objects.filter(team=self.team).count()
        data: dict = {"name": "Gated survey", "type": "popover", "questions": [{"type": "open", "question": "Q?"}]}
        if with_targeting:
            data["targeting_flag_filters"] = {
                "groups": [
                    {
                        "properties": [
                            {"key": "email", "value": "@example.com", "operator": "icontains", "type": "person"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            }

        with patch("products.approvals.backend.ownership.scope_by_owner_enabled", return_value=scoped_by_owner):
            response = self.client.post(f"/api/projects/{self.team.id}/surveys/", data=data, format="json")

        assert response.status_code == expected_status, response.json()
        created = expected_status == status.HTTP_201_CREATED
        if not created:
            assert "approval policy" in response.json()["detail"]
        assert Survey.objects.filter(team=self.team).count() == surveys_before + (1 if created else 0)
        assert not ChangeRequest.objects.filter(team=self.team).exists()
        if created:
            survey = Survey.objects.get(id=response.json()["id"])
            assert survey.internal_targeting_flag is not None
            assert (survey.targeting_flag is not None) == with_targeting

    def test_create_with_a_past_start_date_mints_active_flags_under_an_enable_policy(self) -> None:
        self._create_policy("feature_flag.enable")

        with patch("products.approvals.backend.ownership.scope_by_owner_enabled", return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/surveys/",
                data={
                    "name": "Started survey",
                    "type": "popover",
                    "questions": [{"type": "open", "question": "Q?"}],
                    "start_date": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        survey = Survey.objects.get(id=response.json()["id"])
        assert survey.internal_targeting_flag is not None
        assert survey.internal_targeting_flag.active
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    def test_update_rolls_back_every_edit_when_the_gate_refuses_an_internal_flag(self) -> None:
        self._create_policy("feature_flag.update")

        with patch("products.approvals.backend.ownership.scope_by_owner_enabled", return_value=False):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/surveys/{self.survey.id}/",
                data={
                    "name": "Renamed survey",
                    "response_sampling_interval_type": "day",
                    "response_sampling_interval": 10,
                    "response_sampling_limit": 500,
                    "response_sampling_start_date": datetime(2024, 12, 12).isoformat(),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        self.survey.refresh_from_db()
        assert self.survey.name == "Survey under approval policies"
        assert self.survey.internal_response_sampling_flag is None
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    def test_targeting_filter_change_goes_through_the_rollout_gate(self) -> None:
        self._create_policy("feature_flag.update")
        assert self.survey.targeting_flag is not None
        filters_before = self.survey.targeting_flag.filters

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/",
            data={"targeting_flag_filters": {"groups": [{"properties": [], "rollout_percentage": 50}]}},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert response.json()["status"] == "approval_required"
        self.survey.targeting_flag.refresh_from_db()
        assert self.survey.targeting_flag.filters == filters_before
        change_request = ChangeRequest.objects.get(team=self.team, action_key="feature_flag.update")
        assert response.json()["change_request_id"] == str(change_request.id)

    def test_a_rejected_replacement_keeps_the_existing_targeting_flag(self) -> None:
        self._create_policy("feature_flag.update")
        assert self.survey.targeting_flag is not None
        existing_flag_id = self.survey.targeting_flag.id

        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/",
            data={
                "remove_targeting_flag": True,
                "targeting_flag_filters": {"groups": [{"properties": [], "rollout_percentage": 25}]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert FeatureFlag.objects.filter(pk=existing_flag_id).exists()
        self.survey.refresh_from_db()
        assert self.survey.targeting_flag_id == existing_flag_id
        assert not ChangeRequest.objects.filter(team=self.team).exists()


class TestSurveyListTypeFilter(APIBaseTest):
    def test_filter_by_type(self):
        Survey.objects.create(team=self.team, name="popover survey", type="popover", questions=[])
        Survey.objects.create(team=self.team, name="widget survey", type="widget", questions=[])
        Survey.objects.create(team=self.team, name="hosted survey", type="external_survey", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?type=widget")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["name"], "widget survey")

    def test_filter_by_creator_before_paginating(self):
        own_survey = Survey.objects.create(
            team=self.team,
            name="my survey",
            type="popover",
            questions=[],
            created_by=self.user,
        )
        other_user = User.objects.create_and_join(self.organization, "other@example.com", None)
        Survey.objects.create(
            team=self.team,
            name="someone else's survey",
            type="popover",
            questions=[],
            created_by=other_user,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?created_by={self.user.id}&limit=1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertIsNone(data["next"])
        self.assertEqual([survey["id"] for survey in data["results"]], [str(own_survey.id)])

    def test_filter_by_linked_flag_id(self):
        experiment_flag = FeatureFlag.objects.create(team=self.team, key="experiment-flag", created_by=self.user)
        other_flag = FeatureFlag.objects.create(team=self.team, key="other-flag", created_by=self.user)
        linked_survey = Survey.objects.create(
            team=self.team, name="experiment survey", type="popover", questions=[], linked_flag=experiment_flag
        )
        Survey.objects.create(
            team=self.team, name="other flag survey", type="popover", questions=[], linked_flag=other_flag
        )
        Survey.objects.create(team=self.team, name="unlinked survey", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?linked_flag_id={experiment_flag.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual([survey["id"] for survey in data["results"]], [str(linked_survey.id)])

    @parameterized.expand(
        [
            ("draft", "draft survey"),
            ("running", "running survey"),
            ("complete", "complete survey"),
        ]
    )
    def test_filter_by_status(self, survey_status: str, expected_name: str):
        now = datetime.now(UTC)
        Survey.objects.create(team=self.team, name="draft survey", type="popover", questions=[])
        Survey.objects.create(
            team=self.team,
            name="running survey",
            type="popover",
            questions=[],
            start_date=now,
        )
        Survey.objects.create(
            team=self.team,
            name="complete survey",
            type="popover",
            questions=[],
            start_date=now - timedelta(days=1),
            end_date=now,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?status={survey_status}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["name"], expected_name)

    def test_filter_by_ids(self):
        first = Survey.objects.create(team=self.team, name="first", type="popover", questions=[])
        second = Survey.objects.create(team=self.team, name="second", type="popover", questions=[])
        Survey.objects.create(team=self.team, name="third", type="popover", questions=[])

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?ids={first.id},{second.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual({s["name"] for s in data["results"]}, {"first", "second"})

    def test_filter_by_ids_silently_omits_unknown_ids(self):
        survey = Survey.objects.create(team=self.team, name="exists", type="popover", questions=[])
        missing_id = uuid.uuid4()

        response = self.client.get(f"/api/projects/{self.team.id}/surveys/?ids={survey.id},{missing_id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["id"], str(survey.id))


class TestSurveyStatsPerQuestion(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.rating_qid = str(uuid.uuid4())
        self.choice_qid = str(uuid.uuid4())
        self.open_qid = str(uuid.uuid4())
        self.survey = Survey.objects.create(
            team=self.team,
            name="Per Q",
            type="popover",
            questions=[
                {"id": self.rating_qid, "type": "rating", "question": "1-10 rating?"},
                {
                    "id": self.choice_qid,
                    "type": "single_choice",
                    "question": "Pick one",
                    "choices": ["yes", "no"],
                    "hasOpenChoice": True,
                },
                {"id": self.open_qid, "type": "open", "question": "Free text"},
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )

    def test_per_question_stats_excluded_by_default(self):
        response = self.client.get(f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("per_question_stats", response.json())

    def test_per_question_stats_when_requested(self):
        create_person(team=self.team, distinct_ids=["u-1"])
        create_person(team=self.team, distinct_ids=["u-2"])
        create_person(team=self.team, distinct_ids=["u-3"])
        # u-4 picks the open-choice "Other" with free text — must be redacted to <other>.
        create_person(team=self.team, distinct_ids=["u-4"])
        for distinct_id, rating, choice, text in [
            ("u-1", "9", "yes", "Loved it"),
            ("u-2", "7", "yes", "Good"),
            ("u-3", "3", "no", ""),
            ("u-4", "5", "my own private reason", "Meh"),
        ]:
            _create_event(
                team=self.team,
                event="survey sent",
                distinct_id=distinct_id,
                timestamp="2024-06-10 09:00:00",
                properties={
                    "$survey_id": str(self.survey.id),
                    f"$survey_response_{self.rating_qid}": rating,
                    f"$survey_response_{self.choice_qid}": choice,
                    f"$survey_response_{self.open_qid}": text,
                },
            )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # Rating: 4 responses, distribution by value
        self.assertEqual(per_q[self.rating_qid]["response_count"], 4)
        self.assertEqual(per_q[self.rating_qid]["question_type"], "rating")
        self.assertAlmostEqual(per_q[self.rating_qid]["average"], (9 + 7 + 3 + 5) / 4, places=2)
        self.assertEqual(per_q[self.rating_qid]["distribution"], {"9": 1, "7": 1, "3": 1, "5": 1})

        # Choice: 4 responses. Configured choices ("yes"/"no") shown by value; the free-text
        # open-choice answer is redacted into <other> (its count is kept, the text is not).
        self.assertEqual(per_q[self.choice_qid]["response_count"], 4)
        self.assertEqual(per_q[self.choice_qid]["distribution"], {"yes": 2, "no": 1, "<other>": 1})
        self.assertNotIn("my own private reason", per_q[self.choice_qid]["distribution"])
        self.assertIsNone(per_q[self.choice_qid]["average"])

        # Open: 3 responses (one user left it blank), no distribution
        self.assertEqual(per_q[self.open_qid]["response_count"], 3)
        self.assertEqual(per_q[self.open_qid]["distribution"], {})

    def test_per_question_stats_aggregates_translated_choices(self):
        choice_qid = str(uuid.uuid4())
        survey = Survey.objects.create(
            team=self.team,
            name="Translated",
            type="popover",
            questions=[
                {
                    "id": choice_qid,
                    "type": "single_choice",
                    "question": "Pick one",
                    "choices": ["yes", "no"],
                    "translations": {"zh-cn": {"choices": ["是", "否"]}},
                },
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )
        for distinct_id, choice in [("u-1", "yes"), ("u-2", "是"), ("u-3", "否")]:
            create_person(team=self.team, distinct_ids=[distinct_id])
            _create_event(
                team=self.team,
                event="survey sent",
                distinct_id=distinct_id,
                timestamp="2024-06-10 09:00:00",
                properties={"$survey_id": str(survey.id), f"$survey_response_{choice_qid}": choice},
            )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # The Chinese "是" answer folds into base "yes"; nothing is redacted into <other>.
        self.assertEqual(per_q[choice_qid]["distribution"], {"yes": 2, "no": 1})
        self.assertEqual(per_q[choice_qid]["response_count"], 3)

    def test_per_question_stats_translation_does_not_remap_base_choice(self):
        choice_qid = str(uuid.uuid4())
        survey = Survey.objects.create(
            team=self.team,
            name="Collision",
            type="popover",
            questions=[
                {
                    "id": choice_qid,
                    "type": "single_choice",
                    "question": "Pick one",
                    "choices": ["yes", "no"],
                    # Translation reuses base "yes" for the second option; base answers must win.
                    "translations": {"fr": {"choices": ["oui", "yes"]}},
                },
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )
        for distinct_id, choice in [("u-1", "yes"), ("u-2", "yes"), ("u-3", "oui")]:
            create_person(team=self.team, distinct_ids=[distinct_id])
            _create_event(
                team=self.team,
                event="survey sent",
                distinct_id=distinct_id,
                timestamp="2024-06-10 09:00:00",
                properties={"$survey_id": str(survey.id), f"$survey_response_{choice_qid}": choice},
            )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # Base "yes" answers (2) plus the French "oui" (1) all land on "yes", not "no".
        self.assertEqual(per_q[choice_qid]["distribution"], {"yes": 3})

    def test_per_question_stats_ignores_translations_with_mismatched_length(self):
        choice_qid = str(uuid.uuid4())
        survey = Survey.objects.create(
            team=self.team,
            name="Desync",
            type="popover",
            questions=[
                {
                    "id": choice_qid,
                    "type": "single_choice",
                    "question": "Pick one",
                    "choices": ["yes", "no", "maybe"],
                    # A choice was removed from the base without updating the translation, so the
                    # arrays no longer align by position. Positional mapping is unsafe — the
                    # translated answer must fall into <other>, not be misattributed to a base choice.
                    "translations": {"fr": {"choices": ["oui", "non"]}},
                },
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )
        for distinct_id, choice in [("u-1", "yes"), ("u-2", "oui")]:
            create_person(team=self.team, distinct_ids=[distinct_id])
            _create_event(
                team=self.team,
                event="survey sent",
                distinct_id=distinct_id,
                timestamp="2024-06-10 09:00:00",
                properties={"$survey_id": str(survey.id), f"$survey_response_{choice_qid}": choice},
            )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # Base "yes" still matches; the misaligned French "oui" is bucketed as <other> rather than
        # being folded into the wrong base choice.
        self.assertEqual(per_q[choice_qid]["distribution"], {"yes": 1, "<other>": 1})
        self.assertEqual(per_q[choice_qid]["response_count"], 2)

    def test_per_question_stats_translation_needed_placeholder_is_not_folded_into_base_choice(self):
        choice_qid = str(uuid.uuid4())
        survey = Survey.objects.create(
            team=self.team,
            name="Placeholder",
            type="popover",
            questions=[
                {
                    "id": choice_qid,
                    "type": "single_choice",
                    "question": "Pick one",
                    "choices": ["yes", "no"],
                    # The editor stamped the untranslated placeholder at index 1. A respondent who
                    # literally answers with that string must not be folded into "no".
                    "translations": {"fr": {"choices": ["oui", "[Translation needed]"]}},
                },
            ],
            start_date=datetime(2024, 5, 1, tzinfo=UTC),
        )
        for distinct_id, choice in [("u-1", "yes"), ("u-2", "oui"), ("u-3", "[Translation needed]")]:
            create_person(team=self.team, distinct_ids=[distinct_id])
            _create_event(
                team=self.team,
                event="survey sent",
                distinct_id=distinct_id,
                timestamp="2024-06-10 09:00:00",
                properties={"$survey_id": str(survey.id), f"$survey_response_{choice_qid}": choice},
            )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # "oui" folds into "yes"; the literal placeholder text is bucketed as <other>, not "no".
        self.assertEqual(per_q[choice_qid]["distribution"], {"yes": 2, "<other>": 1})
        self.assertEqual(per_q[choice_qid]["response_count"], 3)

    @parameterized.expand([("survey sent",), ("survey dismissed",), ("survey abandoned",)])
    def test_per_question_stats_merges_answers_across_submission_events(self, last_event: str):
        create_person(team=self.team, distinct_ids=["split-user"])
        submission_id = str(uuid.uuid4())
        # Event 1 (not completed): rating + choice only.
        _create_event(
            team=self.team,
            event="survey sent",
            distinct_id="split-user",
            timestamp="2024-06-10 09:00:00",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.rating_qid}": "9",
                f"$survey_response_{self.choice_qid}": "yes",
                "$survey_completed": "false",
            },
        )
        # Event 2 (completed): open text only — rating/choice are NOT repeated here.
        _create_event(
            team=self.team,
            event=last_event,
            distinct_id="split-user",
            timestamp="2024-06-10 09:01:00",
            properties={
                "$survey_id": str(self.survey.id),
                "$survey_submission_id": submission_id,
                f"$survey_response_{self.open_qid}": "Nice",
                "$survey_completed": last_event == "survey sent",
                "$survey_partially_completed": last_event != "survey sent",
            },
        )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/projects/{self.team.id}/surveys/{self.survey.id}/stats/?include_per_question_stats=true"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        per_q = {q["question_id"]: q for q in response.json()["per_question_stats"]}

        # All three answers count for the single submission, despite living on different events.
        self.assertEqual(per_q[self.rating_qid]["response_count"], 1)
        self.assertEqual(per_q[self.rating_qid]["distribution"], {"9": 1})
        self.assertEqual(per_q[self.choice_qid]["response_count"], 1)
        self.assertEqual(per_q[self.choice_qid]["distribution"], {"yes": 1})
        self.assertEqual(per_q[self.open_qid]["response_count"], 1)


class TestSurveyFeatureFlagScopeWarning(PersonalAPIKeysBaseTest, APIBaseTest):
    SURVEY_PAYLOAD = {
        "name": "Scope warning survey",
        "type": "popover",
        "questions": [{"type": "open", "question": "Q?"}],
    }
    TARGETING_FILTERS = {"groups": [{"properties": [], "rollout_percentage": 50}]}

    def setUp(self):
        super().setUp()
        self.key.scopes = ["survey:write"]
        self.key.save()
        self.auth_headers = {"authorization": f"Bearer {self.value}"}

    def _warning_events(self, mock_logger):
        return [
            call
            for call in mock_logger.warning.call_args_list
            if call.args and call.args[0] == "feature_flag_write_via_other_scope"
        ]

    def _create_survey(self, **extra):
        return self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={**self.SURVEY_PAYLOAD, **extra},
            format="json",
            headers=self.auth_headers,
        )

    def test_create_with_targeting_flag_filters_and_survey_write_only_logs_warning(self):
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self._create_survey(targeting_flag_filters=self.TARGETING_FILTERS)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        events = self._warning_events(mock_logger)
        assert len(events) == 1
        extra = events[0].kwargs
        assert extra["action"] == "survey.create"
        assert extra["team_id"] == self.team.id
        assert extra["scopes"] == ["survey:write"]
        assert extra["auth_kind"] == "personal_api_key"
        assert extra["auth_id"] == self.key.id
        assert extra["user_id"] == self.user.id

    def test_create_without_targeting_flag_filters_does_not_log(self):
        # The auto-managed internal targeting flag is not a user-facing flag, so a plain
        # survey create must not warn (or, once enforced, be blocked).
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self._create_survey()
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._warning_events(mock_logger) == []

    def test_create_with_feature_flag_write_does_not_log(self):
        self.key.scopes = ["survey:write", "feature_flag:write"]
        self.key.save()
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self._create_survey(targeting_flag_filters=self.TARGETING_FILTERS)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._warning_events(mock_logger) == []

    def test_create_with_wildcard_scope_does_not_log(self):
        self.key.scopes = ["*"]
        self.key.save()
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self._create_survey(targeting_flag_filters=self.TARGETING_FILTERS)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._warning_events(mock_logger) == []

    def test_update_payload_only_does_not_log(self):
        self.key.scopes = ["*"]
        self.key.save()
        survey_id = self._create_survey().json()["id"]
        self.key.scopes = ["survey:write"]
        self.key.save()

        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/surveys/{survey_id}/",
                data={"name": "renamed"},
                format="json",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._warning_events(mock_logger) == []

    def test_update_targeting_flag_filters_logs_warning(self):
        self.key.scopes = ["*"]
        self.key.save()
        survey_id = self._create_survey().json()["id"]
        self.key.scopes = ["survey:write"]
        self.key.save()

        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/surveys/{survey_id}/",
                data={"targeting_flag_filters": {"groups": [{"properties": [], "rollout_percentage": 75}]}},
                format="json",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        events = self._warning_events(mock_logger)
        assert len(events) == 1
        assert events[0].kwargs["action"] == "survey.update.targeting_flag_filters"

    def test_update_remove_targeting_flag_logs_warning(self):
        self.key.scopes = ["*"]
        self.key.save()
        survey_id = self._create_survey(
            targeting_flag_filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        ).json()["id"]
        assert Survey.objects.get(pk=survey_id).targeting_flag_id is not None
        self.key.scopes = ["survey:write"]
        self.key.save()

        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/surveys/{survey_id}/",
                data={"remove_targeting_flag": True},
                format="json",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        events = self._warning_events(mock_logger)
        assert len(events) == 1
        assert events[0].kwargs["action"] == "survey.update.remove_targeting_flag"

    def test_destroy_with_targeting_flag_logs_warning(self):
        self.key.scopes = ["*"]
        self.key.save()
        create_response = self._create_survey(
            targeting_flag_filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )
        assert create_response.status_code == status.HTTP_201_CREATED, create_response.json()
        survey_id = create_response.json()["id"]
        assert Survey.objects.get(pk=survey_id).targeting_flag_id is not None
        self.key.scopes = ["survey:write"]
        self.key.save()

        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.delete(
                f"/api/projects/{self.team.id}/surveys/{survey_id}/",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        events = self._warning_events(mock_logger)
        assert len(events) == 1
        assert events[0].kwargs["action"] == "survey.destroy"

    def test_destroy_with_only_internal_targeting_flag_does_not_log(self):
        # The internal targeting flag is PostHog-managed, so deleting a survey that only has
        # one must not warn (or be blocked once enforced).
        survey_id = self._create_survey().json()["id"]
        survey = Survey.objects.get(pk=survey_id)
        assert survey.targeting_flag_id is None
        assert survey.internal_targeting_flag_id is not None

        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.delete(
                f"/api/projects/{self.team.id}/surveys/{survey_id}/",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self._warning_events(mock_logger) == []

    def test_destroy_without_any_flag_does_not_log(self):
        survey = Survey.objects.create(
            team=self.team,
            name="No flag",
            type="popover",
            questions=[{"type": "open", "question": "Q?"}],
        )
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.delete(
                f"/api/projects/{self.team.id}/surveys/{survey.id}/",
                headers=self.auth_headers,
            )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self._warning_events(mock_logger) == []

    def test_session_auth_does_not_log(self):
        self.client.force_login(self.user)
        with patch("products.feature_flags.backend.api.feature_flag.scope_audit_logger") as mock_logger:
            response = self.client.post(
                f"/api/projects/{self.team.id}/surveys/",
                data=self.SURVEY_PAYLOAD,
                format="json",
            )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._warning_events(mock_logger) == []


class TestSurveyFeatureFlagScopeEnforcement(PersonalAPIKeysBaseTest, APIBaseTest):
    # Enforcement (raise 403) is gated behind a rollout flag; force it on for this class.
    SURVEY_PAYLOAD = {
        "name": "Scope enforcement survey",
        "type": "popover",
        "questions": [{"type": "open", "question": "Q?"}],
    }
    TARGETING_FILTERS = {"groups": [{"properties": [], "rollout_percentage": 50}]}

    def setUp(self):
        super().setUp()
        self.key.scopes = ["survey:write"]
        self.key.save()
        self.auth_headers = {"authorization": f"Bearer {self.value}"}
        enforce_patcher = patch(
            "products.feature_flags.backend.api.feature_flag._is_enforce_feature_flag_write_scope_enabled",
            return_value=True,
        )
        enforce_patcher.start()
        self.addCleanup(enforce_patcher.stop)

    def _create_survey(self, **extra):
        return self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={**self.SURVEY_PAYLOAD, **extra},
            format="json",
            headers=self.auth_headers,
        )

    def _create_survey_with_targeting_flag_as_admin(self):
        self.key.scopes = ["*"]
        self.key.save()
        survey_id = self._create_survey(targeting_flag_filters=self.TARGETING_FILTERS).json()["id"]
        assert Survey.objects.get(pk=survey_id).targeting_flag_id is not None
        self.key.scopes = ["survey:write"]
        self.key.save()
        return survey_id

    @parameterized.expand(
        [
            ("survey_write_only", ["survey:write"], status.HTTP_403_FORBIDDEN),
            ("with_feature_flag_write", ["survey:write", "feature_flag:write"], status.HTTP_201_CREATED),
            ("wildcard", ["*"], status.HTTP_201_CREATED),
        ]
    )
    def test_create_with_targeting_flag_filters_scope_matrix(self, _name, scopes, expected_status):
        self.key.scopes = scopes
        self.key.save()
        response = self._create_survey(targeting_flag_filters=self.TARGETING_FILTERS)
        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_403_FORBIDDEN:
            assert "feature_flag:write" in response.json()["detail"]
            assert Survey.objects.filter(name=self.SURVEY_PAYLOAD["name"]).count() == 0

    def test_create_without_targeting_flag_filters_is_allowed(self):
        # Regression guard: plain survey create only touches the internal flag, which stays ungated.
        response = self._create_survey()
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_create_attaching_existing_targeting_flag_is_denied(self):
        # Pointing a survey at an arbitrary existing flag (which the lifecycle sync can toggle)
        # must require feature_flag:write.
        flag = FeatureFlag.objects.create(team=self.team, key="survey-attach-existing", created_by=self.user)
        response = self._create_survey(targeting_flag_id=flag.id)
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert "feature_flag:write" in response.json()["detail"]

    def test_update_attaching_existing_targeting_flag_is_denied(self):
        flag = FeatureFlag.objects.create(team=self.team, key="survey-attach-existing-2", created_by=self.user)
        survey_id = self._create_survey().json()["id"]
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={"targeting_flag_id": flag.id},
            format="json",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_update_targeting_flag_filters_is_denied(self):
        survey_id = self._create_survey_with_targeting_flag_as_admin()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={"targeting_flag_filters": {"groups": [{"properties": [], "rollout_percentage": 75}]}},
            format="json",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_update_remove_targeting_flag_is_denied(self):
        survey_id = self._create_survey_with_targeting_flag_as_admin()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={"remove_targeting_flag": True},
            format="json",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert Survey.objects.get(pk=survey_id).targeting_flag_id is not None

    def test_update_payload_only_is_allowed(self):
        survey_id = self._create_survey_with_targeting_flag_as_admin()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            data={"name": "renamed"},
            format="json",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_destroy_with_targeting_flag_is_denied(self):
        survey_id = self._create_survey_with_targeting_flag_as_admin()
        response = self.client.delete(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert Survey.objects.filter(pk=survey_id).exists()

    def test_destroy_with_only_internal_targeting_flag_is_allowed(self):
        survey_id = self._create_survey().json()["id"]
        survey = Survey.objects.get(pk=survey_id)
        assert survey.targeting_flag_id is None
        assert survey.internal_targeting_flag_id is not None
        response = self.client.delete(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/",
            headers=self.auth_headers,
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT

    @parameterized.expand(
        [
            ("launch", False, ["survey:write"], "post", "surveys/{survey_id}/launch/"),
            ("stop", True, ["survey:write"], "post", "surveys/{survey_id}/stop/"),
            ("delete_from_file_tree", True, ["file_system:write"], "delete", "file_system/{file_id}/"),
        ]
    )
    def test_a_write_that_changes_an_attached_existing_flag_is_denied(
        self, _name: str, running: bool, scopes: list[str], method: str, path: str
    ) -> None:
        flag = FeatureFlag.objects.create(team=self.team, key="checkout-redesign", created_by=self.user, active=running)
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="attached",
            type="popover",
            questions=self.SURVEY_PAYLOAD["questions"],
            targeting_flag=flag,
            start_date=datetime(2024, 1, 1, tzinfo=UTC) if running else None,
        )
        file_id = FileSystem.objects.get(team=self.team, type="survey", ref=str(survey.id)).id
        self.key.scopes = scopes
        self.key.save()

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/{path.format(survey_id=survey.id, file_id=file_id)}",
            headers=self.auth_headers,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "feature_flag:write" in response.json()["detail"]
        assert FeatureFlag.objects.filter(id=flag.id, active=running).exists()

    def test_launch_with_a_targeting_flag_the_survey_made_is_allowed(self) -> None:
        survey_id = self._create_survey_with_targeting_flag_as_admin()
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/{survey_id}/launch/", headers=self.auth_headers
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert FeatureFlag.objects.get(survey_targeting_flag=survey_id).active

    def test_session_auth_is_allowed(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={**self.SURVEY_PAYLOAD, "targeting_flag_filters": self.TARGETING_FILTERS},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()


@patch("products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True)
class TestSurveyTargetingFlagAccessControl(APIBaseTest):
    QUESTIONS = [{"type": "open", "question": "Why's a hedgehog?"}]
    FILTERS = {"groups": [{"properties": [], "rollout_percentage": 50}]}
    KEY_SURVEYS_GIVE_THEIR_OWN_FLAGS = "survey-targeting-checkout"

    def setUp(self):
        super().setUp()
        self.flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="checkout-redesign", filters=self.FILTERS, active=True
        )
        self.member = self._create_user("survey-member@example.com")

    def _restrict_flags_to_viewer(self, flag: FeatureFlag | None = None) -> None:
        AccessControl.objects.create(
            team=self.team,
            resource="feature_flag",
            resource_id=str(flag.id) if flag else None,
            access_level="viewer",
        )

    def _flag_state(self, flag: FeatureFlag) -> dict[str, Any]:
        return dict(FeatureFlag.objects.values("active", "filters", "deleted").get(id=flag.id))

    @parameterized.expand([("standalone_key", "checkout-redesign"), ("survey_made_key", "survey-targeting-checkout")])
    def test_adopting_a_flag_needs_editor_access_to_it(self, _name: str, key: str) -> None:
        self.flag.key = key
        self.flag.save()
        self._restrict_flags_to_viewer(self.flag)
        stored = Survey.objects.create(
            team=self.team, created_by=self.member, name="stored", type="popover", questions=self.QUESTIONS
        )
        self.client.force_login(self.member)

        created = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={"name": "new", "type": "popover", "questions": self.QUESTIONS, "targeting_flag_id": self.flag.id},
            format="json",
        )
        edited = self.client.patch(
            f"/api/projects/{self.team.id}/surveys/{stored.id}/",
            data={"targeting_flag_id": self.flag.id},
            format="json",
        )

        assert created.status_code == status.HTTP_403_FORBIDDEN, created.json()
        assert edited.status_code == status.HTTP_403_FORBIDDEN, edited.json()
        assert not Survey.objects.filter(targeting_flag=self.flag).exists()

    @parameterized.expand(
        [
            ("launch", False, "post", "surveys/{survey_id}/launch/", None),
            ("stop", True, "post", "surveys/{survey_id}/stop/", None),
            ("archive", True, "patch", "surveys/{survey_id}/", {"archived": True}),
            ("edit_filters", True, "patch", "surveys/{survey_id}/", {"targeting_flag_filters": {"groups": []}}),
            ("remove_flag", True, "patch", "surveys/{survey_id}/", {"remove_targeting_flag": True}),
            ("delete_survey", True, "delete", "surveys/{survey_id}/", None),
            ("delete_from_file_tree", True, "delete", "file_system/{file_id}/", None),
        ]
    )
    def test_a_survey_write_that_changes_an_adopted_flag_needs_editor_access_to_it(
        self, _name: str, running: bool, method: str, path: str, data: dict[str, Any] | None
    ) -> None:
        self._restrict_flags_to_viewer(self.flag)
        self.flag.key = self.KEY_SURVEYS_GIVE_THEIR_OWN_FLAGS
        self.flag.active = running
        self.flag.save()
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="adopted",
            type="popover",
            questions=self.QUESTIONS,
            targeting_flag=self.flag,
            targeting_flag_minted=False,
            start_date=datetime(2024, 1, 1, tzinfo=UTC) if running else None,
        )
        flag_before = self._flag_state(self.flag)
        file_id = FileSystem.objects.get(team=self.team, type="survey", ref=str(survey.id)).id
        self.client.force_login(self.member)

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/{path.format(survey_id=survey.id, file_id=file_id)}",
            data=data,
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert self._flag_state(self.flag) == flag_before
        survey.refresh_from_db()
        assert (survey.start_date is not None, survey.end_date, survey.archived, survey.targeting_flag_id) == (
            running,
            None,
            False,
            self.flag.id,
        )

    @parameterized.expand([("on_create",), ("on_update",)])
    def test_attaching_a_flag_records_that_the_survey_did_not_make_it(self, route: str) -> None:
        self.flag.key = self.KEY_SURVEYS_GIVE_THEIR_OWN_FLAGS
        self.flag.active = False
        self.flag.save()
        attached = {"targeting_flag_id": self.flag.id}
        created = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "new",
                "type": "popover",
                "questions": self.QUESTIONS,
                **(attached if route == "on_create" else {}),
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        survey_url = f"/api/projects/{self.team.id}/surveys/{created.json()['id']}/"
        if route == "on_update":
            edited = self.client.patch(survey_url, data=attached, format="json")
            assert edited.status_code == status.HTTP_200_OK, edited.json()
        self._restrict_flags_to_viewer(self.flag)
        self.client.force_login(self.member)

        launched = self.client.post(f"{survey_url}launch/")

        assert launched.status_code == status.HTTP_403_FORBIDDEN, launched.content
        assert not FeatureFlag.objects.get(id=self.flag.id).active

    @parameterized.expand(
        [
            ("standalone_key", "checkout-redesign", status.HTTP_403_FORBIDDEN),
            ("key_surveys_give_their_own_flags", KEY_SURVEYS_GIVE_THEIR_OWN_FLAGS, status.HTTP_200_OK),
        ]
    )
    def test_a_survey_with_no_recorded_flag_origin_falls_back_to_the_flag_key(
        self, _name: str, key: str, expected_status: int
    ) -> None:
        self.flag.key = key
        self.flag.active = False
        self.flag.save()
        self._restrict_flags_to_viewer(self.flag)
        survey = Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="saved earlier",
            type="popover",
            questions=self.QUESTIONS,
            targeting_flag=self.flag,
        )
        self.client.force_login(self.member)

        launched = self.client.post(f"/api/projects/{self.team.id}/surveys/{survey.id}/launch/")

        assert launched.status_code == expected_status, launched.content

    def test_a_flag_the_survey_made_follows_survey_access(self) -> None:
        self._restrict_flags_to_viewer()
        created = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "new",
                "type": "popover",
                "questions": self.QUESTIONS,
                "targeting_flag_filters": self.FILTERS,
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        survey_url = f"/api/projects/{self.team.id}/surveys/{created.json()['id']}/"
        flag_ids = [created.json()[field]["id"] for field in ("targeting_flag", "internal_targeting_flag")]
        FeatureFlag.objects.filter(id=flag_ids[0]).update(key="renamed-by-a-flag-editor")
        # The iteration task makes the internal flag with the survey id as its key.
        FeatureFlag.objects.filter(id=flag_ids[1]).update(key=created.json()["id"])
        self.client.force_login(self.member)

        launched = self.client.post(f"{survey_url}launch/")
        active_after_launch = list(FeatureFlag.objects.filter(id__in=flag_ids).values_list("active", flat=True))
        deleted = self.client.delete(survey_url)

        assert launched.status_code == status.HTTP_200_OK, launched.json()
        assert active_after_launch == [True, True]
        assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.content
