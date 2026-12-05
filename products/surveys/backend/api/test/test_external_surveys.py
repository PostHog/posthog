import re
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.models import Organization, ProxyRecord
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions

from products.surveys.backend.models import Survey

EXTERNAL_SITE_URL = "https://app.posthog-test.example"
OWN_PROXY_DOMAIN = "surveys.own-org.example.com"
OTHER_PROXY_DOMAIN = "surveys.other-org.example.com"


class TestExternalSurveys(APIBaseTest):
    """
    Test suite for external survey functionality including the public_survey_page view.
    Focuses on security, performance, and proper survey rendering.
    """

    def setUp(self):
        super().setUp()
        cache.clear()

    def get_json_script_value(self, content: str, script_id: str) -> object:
        script_match = re.search(rf'<script[^>]*id="{script_id}"[^>]*>(.*?)</script>', content, re.DOTALL)
        assert script_match is not None

        return json.loads(script_match.group(1))

    def get_html_lang(self, content: str) -> str | None:
        html_tag = re.search(r"<html\b[^>]*>", content, re.DOTALL)
        assert html_tag is not None

        lang = re.search(r'\blang="([^"]*)"', html_tag.group(0))
        return lang.group(1) if lang else None

    def create_external_survey(self, **kwargs):
        """Helper method to create external surveys for testing"""
        # Generate unique name to avoid constraint violations
        unique_name = kwargs.get("name", f"Test External Survey {uuid.uuid4().hex[:8]}")
        default_data = {
            "team": self.team,
            "name": unique_name,
            "type": Survey.SurveyType.EXTERNAL_SURVEY,
            "questions": [
                {
                    "id": str(uuid.uuid4()),
                    "type": "open",
                    "question": "What do you think of our product?",
                }
            ],
            "appearance": {
                "backgroundColor": "#1d4ed8",
                "submitButtonColor": "#2563eb",
            },
            "start_date": datetime.now(UTC) - timedelta(days=1),
            "end_date": None,
            "archived": False,
        }
        default_data.update(kwargs)
        return Survey.objects.create(**default_data)

    # SECURITY TESTS

    def test_xss_prevention_in_survey_data(self):
        xss_payload = "</script><script>alert(1)</script>"
        survey = self.create_external_survey(
            name=xss_payload,
            questions=[
                {
                    "id": str(uuid.uuid4()),
                    "type": "open",
                    "question": xss_payload,
                    "description": xss_payload,
                }
            ],
            appearance={
                "backgroundColor": xss_payload,
                "submitButtonText": xss_payload,
            },
        )

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        content = response.content.decode()

        assert xss_payload not in content
        assert "\\u003C/script\\u003E" in content or "\\u003c/script\\u003e" in content

    @parameterized.expand(
        [
            (
                "null_appearance",
                None,
                None,
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thank you for your feedback!"},
            ),
            (
                "team_header_html_is_sanitized",
                None,
                {"appearance": {"thankYouMessageHeader": "<script>alert(1)</script>Thanks"}},
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thanks"},
            ),
            (
                "team_appearance_not_an_object",
                None,
                {"appearance": "dark"},
                {"displayThankYouMessage": True, "thankYouMessageHeader": "Thank you for your feedback!"},
            ),
            ("saved_opt_out", {"displayThankYouMessage": False}, None, {"displayThankYouMessage": False}),
            ("saved_partial", {"backgroundColor": "#1d4ed8"}, None, {"backgroundColor": "#1d4ed8"}),
        ]
    )
    def test_hosted_page_shows_confirmation_screen_for_unset_appearance(
        self, _name: str, appearance: dict | None, survey_config: dict | None, expected: dict
    ) -> None:
        if survey_config:
            self.team.survey_config = survey_config
            self.team.save(update_fields=["survey_config"])
        survey = self.create_external_survey(appearance=appearance)

        response = self.client.get(f"/external_surveys/{survey.id}/")

        assert response.status_code == 200
        assert response.context["survey_data"]["appearance"] == expected

    def test_valid_survey_id_required(self):
        """Test that invalid survey IDs are rejected"""
        # Invalid UUID format
        response = self.client.get(f"/external_surveys/invalid-id/")
        assert response.status_code == 400
        assert "Invalid request" in response.content.decode()

        # Valid UUID format but non-existent survey
        fake_uuid = str(uuid.uuid4())
        response = self.client.get(f"/external_surveys/{fake_uuid}/")
        assert response.status_code == 404
        assert "Survey not available" in response.content.decode()

    def test_only_external_surveys_accessible(self):
        """Test that only external survey types can be accessed via public URL"""
        # Create non-external survey
        popover_survey = self.create_external_survey(type=Survey.SurveyType.POPOVER, name="Popover Survey")

        response = self.client.get(f"/external_surveys/{popover_survey.id}/")
        assert response.status_code == 404
        assert "Feels quiet in here" in response.content.decode()

    def test_archived_surveys_not_accessible(self):
        """Test that archived surveys return 404"""
        survey = self.create_external_survey(archived=True)

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 404
        assert "Feels quiet in here" in response.content.decode()

    def test_error_page_includes_survey_appearance(self):
        survey = self.create_external_survey(
            archived=True,
            appearance={"backgroundColor": "#1a1a2e", "textColor": "#e0e0e0"},
        )

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 404
        content = response.content.decode()
        assert "#1a1a2e" in content
        assert "#e0e0e0" in content

    def test_survey_must_be_running(self):
        """Test survey availability based on start/end dates"""
        # Survey not started yet
        future_survey = self.create_external_survey(start_date=datetime.now(UTC) + timedelta(days=1))
        response = self.client.get(f"/external_surveys/{future_survey.id}/")
        assert response.status_code == 404
        assert "Feels quiet in here" in response.content.decode()

        # Survey ended
        ended_survey = self.create_external_survey(
            start_date=datetime.now(UTC) - timedelta(days=2), end_date=datetime.now(UTC) - timedelta(days=1)
        )
        response = self.client.get(f"/external_surveys/{ended_survey.id}/")
        assert response.status_code == 404
        assert "Feels quiet in here" in response.content.decode()

        # Survey never started
        never_started_survey = self.create_external_survey(start_date=None)
        response = self.client.get(f"/external_surveys/{never_started_survey.id}/")
        assert response.status_code == 404
        assert "Feels quiet in here" in response.content.decode()

    def test_security_headers_present(self):
        """Test that proper security headers are set"""
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        csp = response["Content-Security-Policy"]
        csp_directives = csp.split("; ")
        sandbox_tokens = csp_directives[0].split()
        assert sandbox_tokens[0] == "sandbox"
        assert "allow-scripts" in sandbox_tokens
        assert "allow-same-origin" not in sandbox_tokens
        assert "allow-popups-to-escape-sandbox" not in sandbox_tokens
        assert "allow-top-navigation" not in sandbox_tokens
        assert "script-src-attr 'none'" in csp_directives
        assert "unsafe-inline" not in csp
        assert response["Referrer-Policy"] == "no-referrer"

        # Check security headers - iframe embedding disabled by default
        assert response["X-Frame-Options"] == "DENY"
        assert "Cache-Control" in response
        assert "Vary" in response

    def test_uses_memory_persistence_in_opaque_origin_sandbox(self) -> None:
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/")

        assert response.status_code == 200
        content = response.content.decode()
        assert "persistence: 'memory'" in content
        assert "persistence: 'sessionStorage'" not in content

    @parameterized.expand(
        [
            ("invalid_id", "not-a-uuid", 400),
            ("missing_survey", str(uuid.uuid4()), 404),
        ]
    )
    def test_error_responses_are_sandboxed(self, _name: str, survey_id: str, expected_status: int) -> None:
        response = self.client.get(f"/external_surveys/{survey_id}/")

        assert response.status_code == expected_status
        sandbox_tokens = response["Content-Security-Policy"].split("; ", 1)[0].split()
        assert sandbox_tokens[0] == "sandbox"
        assert "allow-same-origin" not in sandbox_tokens

    @parameterized.expand(
        [
            ("survey_domain", "posthogsurveys.com", True),
            ("eu_survey_domain", "eu.posthogsurveys.com", True),
            ("app_host", "testserver", False),
            ("customer_proxy", OWN_PROXY_DOMAIN, False),
            ("lookalike_domain", "notposthogsurveys.com", False),
        ]
    )
    def test_only_the_survey_domain_gives_pages_their_own_origin(
        self, _name: str, host: str, expect_same_origin: bool
    ) -> None:
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/", HTTP_HOST=host)

        assert response.status_code == 200
        sandbox_tokens = response["Content-Security-Policy"].split("; ", 1)[0].split()
        assert sandbox_tokens[0] == "sandbox"
        assert ("allow-same-origin" in sandbox_tokens) == expect_same_origin

    def test_iframe_embedding_enabled_removes_x_frame_options(self):
        """Test that X-Frame-Options is removed when iframe embedding is enabled"""
        survey = self.create_external_survey(enable_iframe_embedding=True)

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        # X-Frame-Options should not be present when iframe embedding is enabled
        assert "X-Frame-Options" not in response
        assert "Cache-Control" in response
        assert "Vary" in response

    def test_no_sensitive_data_exposed(self):
        """Test that sensitive survey data is not exposed in the template"""
        survey = self.create_external_survey(description="SENSITIVE: Internal team feedback for Q4 planning")

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        # Description should not be in the response
        assert "SENSITIVE" not in response.content.decode()
        assert "Internal team feedback" not in response.content.decode()

    def test_safe_translations_are_exposed_without_survey_description(self):
        survey = self.create_external_survey(
            description="SENSITIVE: Internal default description",
            translations={
                "es": {
                    "name": "Encuesta traducida",
                    "description": "SENSITIVE: Internal translated description",
                    "thankYouMessageHeader": "Gracias",
                    "thankYouMessageDescription": "Agradecemos tus comentarios",
                    "thankYouMessageCloseButtonText": "Cerrar",
                },
                "fr": {
                    "description": "SENSITIVE: Description interne uniquement",
                },
            },
            questions=[
                {
                    "id": str(uuid.uuid4()),
                    "type": "open",
                    "question": "What do you think of our product?",
                    "description": "Question description",
                    "translations": {
                        "es": {
                            "question": "¿Qué opinas de nuestro producto?",
                            "description": "Descripción de la pregunta",
                        }
                    },
                }
            ],
        )

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        content = response.content.decode()
        assert "SENSITIVE" not in content

        survey_match = re.search(r'<script[^>]*id="survey-data"[^>]*>(.*?)</script>', content, re.DOTALL)
        assert survey_match is not None

        survey_data = json.loads(survey_match.group(1))
        assert "description" not in survey_data
        assert survey_data["translations"] == {
            "es": {
                "name": "Encuesta traducida",
                "thankYouMessageHeader": "Gracias",
                "thankYouMessageDescription": "Agradecemos tus comentarios",
                "thankYouMessageCloseButtonText": "Cerrar",
            }
        }
        assert survey_data["questions"][0]["translations"]["es"] == {
            "question": "¿Qué opinas de nuestro producto?",
            "description": "Descripción de la pregunta",
        }

    # FUNCTIONALITY TESTS

    def test_organization_ip_restrictions_do_not_block_public_survey(self):
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        self.client.force_login(self.user)
        survey = self.create_external_survey()
        self.assertEqual(self.client.get(f"/external_surveys/{survey.id}/").status_code, 200)

    def test_successful_survey_rendering(self):
        """Test that a valid external survey renders correctly"""
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/", REMOTE_ADDR="198.51.100.7")
        assert response.status_code == 200

        # Check that essential elements are present
        content = response.content.decode()
        assert survey.name in content
        assert str(survey.id) in content
        assert "posthog-survey-container" in content

        # Check PostHog configuration is injected
        assert "projectConfig" in content
        assert survey.team.api_token in content

    def test_survey_appearance_configuration(self):
        """Test that survey appearance settings are properly injected"""
        survey = self.create_external_survey(
            appearance={"backgroundColor": "#ff0000", "submitButtonColor": "#00ff00", "borderRadius": "12px"}
        )

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        # Check appearance data is injected
        content = response.content.decode()
        assert "survey.appearance" in content
        assert "#ff0000" in content
        assert "#00ff00" in content

    def test_project_config_injection(self):
        """Test that project configuration is properly injected"""
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        # Verify project config contains required fields
        content = response.content.decode()
        assert "projectConfig" in content
        assert survey.team.api_token in content

        # Extract and validate project config JSON from json_script tag
        import re

        config_match = re.search(r'<script[^>]*id="project-config"[^>]*>(.*?)</script>', content, re.DOTALL)
        assert config_match is not None

        project_config = json.loads(config_match.group(1))
        assert "token" in project_config

    @parameterized.expand(
        [
            ("app_host", "testserver"),
            ("proxy_host", "surveys.proxy-domain.example.com"),
        ]
    )
    @override_settings(SITE_URL=EXTERNAL_SITE_URL, USE_X_FORWARDED_HOST=True)
    def test_pages_load_no_external_assets_on_any_host(self, _name, host):
        survey = self.create_external_survey()

        page = self.client.get(
            f"/external_surveys/{survey.id}/",
            HTTP_HOST=host,
            HTTP_X_FORWARDED_HOST="forwarded.proxy-domain.example.com",
        )
        error_page = self.client.get("/external_surveys/not-a-uuid/", HTTP_HOST=host)

        assert page.status_code == 200
        assert error_page.status_code == 400
        page_content = page.content.decode()
        error_content = error_page.content.decode()
        assert ".PostHogHostedSurvey {" in page_content
        for content in (page_content, error_content):
            assert not re.search(r'(?:href|src)="[^"]*/static/', content)
            assert '<link rel="stylesheet"' not in content
            assert EXTERNAL_SITE_URL not in content
        # The page script takes the capture host from the browser URL. A client can set these
        # headers, so neither may reach the page and choose where the SDK loads from.
        assert "proxy-domain.example.com" not in page_content
        assert "api_host: window.location.origin," in page_content

    @parameterized.expand(
        [
            ("survey_domain", "posthogsurveys.com", True, "?q0=5", 200, None),
            (
                "survey_domain_missing_survey",
                "posthogsurveys.com",
                False,
                "?q0=5",
                302,
                "https://eu.posthogsurveys.com/{id}?q0=5",
            ),
            ("eu_survey_domain_missing_survey", "eu.posthogsurveys.com", False, "", 404, None),
            ("us_survey_domain_missing_survey", "us.posthogsurveys.com", False, "", 404, None),
        ]
    )
    def test_survey_domain_sends_surveys_it_does_not_have_to_eu(
        self,
        _name: str,
        host: str,
        survey_exists: bool,
        query: str,
        expected_status: int,
        expected_location: str | None,
    ) -> None:
        survey_id = self.create_external_survey().id if survey_exists else uuid.uuid4()

        response = self.client.get(f"/external_surveys/{survey_id}/{query}", HTTP_HOST=host)

        assert response.status_code == expected_status
        assert response.get("Location") == (expected_location and expected_location.format(id=survey_id))

    @parameterized.expand(
        [
            ("own_proxy_domain", OWN_PROXY_DOMAIN, {}, {}, 200, "Quarterly feedback"),
            ("unregistered_host", "surveys.self-run-proxy.example.com", {}, {}, 200, "Quarterly feedback"),
            (
                "other_org_record_for_posthog_survey_domain",
                "posthogsurveys.com",
                {"domain": "posthogsurveys.com", "status": ProxyRecord.Status.TIMED_OUT},
                {},
                200,
                "Quarterly feedback",
            ),
            (
                "other_org_record_for_posthog_eu_survey_domain",
                "eu.posthogsurveys.com",
                {"domain": "eu.posthogsurveys.com"},
                {},
                200,
                "Quarterly feedback",
            ),
            ("other_org_proxy_domain", OTHER_PROXY_DOMAIN, {}, {}, 404, "Survey not available"),
            (
                "other_org_domain_stored_mixed_case",
                OTHER_PROXY_DOMAIN,
                {"domain": "Surveys.Other-Org.example.com"},
                {},
                404,
                "Survey not available",
            ),
            (
                "other_org_record_being_deleted",
                OTHER_PROXY_DOMAIN,
                {"status": ProxyRecord.Status.DELETING},
                {},
                404,
                "Survey not available",
            ),
            (
                "other_org_record_retrying",
                OTHER_PROXY_DOMAIN,
                {"status": ProxyRecord.Status.WAITING},
                {},
                404,
                "Survey not available",
            ),
            (
                "other_org_proxy_domain_archived_survey",
                OTHER_PROXY_DOMAIN,
                {},
                {"archived": True},
                404,
                "Survey not available",
            ),
        ]
    )
    @override_settings(USE_X_FORWARDED_HOST=True)
    def test_managed_proxy_domain_serves_only_its_own_organization_surveys(
        self,
        _name: str,
        host: str,
        other_record_overrides: dict,
        survey_overrides: dict,
        expected_status: int,
        expected_text: str,
    ) -> None:
        survey = self.create_external_survey(name="Quarterly feedback", **survey_overrides)
        ProxyRecord.objects.create(
            organization=self.organization,
            domain=OWN_PROXY_DOMAIN,
            target_cname="own.proxy.example.com",
            status=ProxyRecord.Status.VALID,
        )
        ProxyRecord.objects.create(
            **{
                "organization": Organization.objects.create(name="Other organization"),
                "domain": OTHER_PROXY_DOMAIN,
                "target_cname": "other.proxy.example.com",
                "status": ProxyRecord.Status.VALID,
                **other_record_overrides,
            }
        )

        response = self.client.get(
            f"/external_surveys/{survey.id}/", HTTP_HOST=host, HTTP_X_FORWARDED_HOST="testserver"
        )

        assert response.status_code == expected_status
        assert expected_text in response.content.decode()

    @parameterized.expand(
        [
            ("base_locale", "es", "es"),
            ("locale_with_region", "en-US", "en-US"),
            ("locale_with_script_and_region", "zh-Hant-TW", "zh-Hant-TW"),
        ]
    )
    def test_valid_display_language_query_param_configures_sdk_override(
        self, _name: str, locale: str, expected_display_language: str
    ):
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/?display_language={locale}&campaign=spring")
        assert response.status_code == 200

        content = response.content.decode()
        assert self.get_html_lang(content) == expected_display_language
        assert self.get_json_script_value(content, "display-language") == expected_display_language
        assert "config.override_display_language = displayLanguage" in content

    @parameterized.expand(
        [
            ("javascript_url", "javascript:alert(1)"),
            ("empty_value", ""),
            ("overlong_value", "x" * 36),
            ("numeric_base", "1234"),
            ("underscore_separator", "pt_BR"),
        ]
    )
    def test_invalid_display_language_query_param_is_ignored(self, _name: str, locale: str):
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/?display_language={locale}")
        assert response.status_code == 200

        content = response.content.decode()
        assert self.get_html_lang(content) == "en"
        assert self.get_json_script_value(content, "display-language") is None

    def test_display_language_query_param_is_not_added_to_survey_event_properties(self):
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/?display_language=es&campaign=spring")
        assert response.status_code == 200

        content = response.content.decode()
        ignored_params_match = re.search(r"const URL_PARAMS_TO_IGNORE = \[(.*?)\];", content)
        assert ignored_params_match is not None
        ignored_params = re.findall(r"'([^']+)'", ignored_params_match.group(1))

        survey_event_properties = {}
        for key, value in parse_qsl("display_language=es&campaign=spring"):
            if key.lower() not in ignored_params and not re.match(r"^q\d+$", key.lower()):
                survey_event_properties[key] = value

        assert survey_event_properties == {"campaign": "spring"}

    # PERFORMANCE & CACHING TESTS

    def test_caching_headers(self):
        """Test that appropriate caching headers are set"""
        survey = self.create_external_survey()

        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

        cache_control = response.get("Cache-Control", "")
        assert "public" in cache_control
        assert "max-age=300" in cache_control  # 5 minutes as per CACHE_TIMEOUT_SECONDS

    # ERROR HANDLING TESTS

    @patch("products.surveys.backend.api.survey.logger")
    def test_database_error_handling(self, mock_logger):
        """Test proper error handling for database errors"""
        with patch("products.surveys.backend.models.Survey.objects.select_related") as mock_select:
            mock_select.side_effect = Exception("Database connection error")

            fake_uuid = str(uuid.uuid4())
            response = self.client.get(f"/external_surveys/{fake_uuid}/")

            assert response.status_code == 503
            assert "Service unavailable" in response.content.decode()
            mock_logger.exception.assert_called_once()

    @patch("products.surveys.backend.api.survey.capture_exception")
    def test_exception_reporting(self, mock_capture):
        """Test that exceptions are properly reported to error tracking"""
        with patch("products.surveys.backend.models.Survey.objects.select_related") as mock_select:
            test_exception = Exception("Test error")
            mock_select.side_effect = test_exception

            fake_uuid = str(uuid.uuid4())
            self.client.get(f"/external_surveys/{fake_uuid}/")

            mock_capture.assert_called_once_with(test_exception)

    # INTEGRATION TESTS

    def test_cors_options_request(self):
        """Test that OPTIONS requests are handled for CORS"""
        survey = self.create_external_survey()

        response = self.client.options(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200

    def test_csrf_exemption(self):
        """Test that the view is properly exempt from CSRF protection"""
        survey = self.create_external_survey()

        # This should work without CSRF token
        response = self.client.get(f"/external_surveys/{survey.id}/")
        assert response.status_code == 200


class TestExternalSurveysURLs(SimpleTestCase):
    """Test URL routing for external surveys"""

    @patch("products.surveys.backend.api.survey.Survey.objects.select_related")
    def test_survey_url_pattern(self, mock_select_related: MagicMock) -> None:
        """Test that survey URLs are properly routed"""
        survey_id = str(uuid.uuid4())
        mock_select_related.return_value.get.side_effect = Survey.DoesNotExist

        # Test that the URL pattern matches correctly (should return 404 for non-existent survey)
        response = self.client.get(f"/external_surveys/{survey_id}/")
        # We expect 404 since survey doesn't exist, but URL should be routed correctly
        assert response.status_code == 404
        assert "Survey not available" in response.content.decode()

    @parameterized.expand(
        [
            ("api", "posthogsurveys.com", "/api/users/@me/"),
            ("login", "posthogsurveys.com", "/api/login/"),
            ("social_login", "posthogsurveys.com", "/login/google-oauth2/"),
            ("admin", "eu.posthogsurveys.com", "/admin/"),
            ("app_page", "eu.posthogsurveys.com", "/project/1/surveys"),
        ]
    )
    def test_survey_domain_serves_nothing_but_survey_pages(self, _name: str, host: str, path: str) -> None:
        response = self.client.get(path, HTTP_HOST=host)

        assert response.status_code == 404
        assert not response.cookies
