import json
from datetime import timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase
from django.utils import timezone
from django.utils.module_loading import import_string

from drf_spectacular.plumbing import get_override
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.constants import AvailableFeature
from posthog.hogql_queries.ai.utils import HEAVY_COLUMN_NAMES, HEAVY_COLUMN_TO_PROPERTY
from posthog.models import Organization, OrganizationMembership, PersonalAPIKey, Project, Team, User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.temporal.ai_observability.evaluation_llm_judge import BooleanEvalResult

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.api.evaluations import (
    EvaluationSerializer,
    ModelConfigurationSerializer,
    TestHogRequestSerializer as HogRequestSerializer,
    _TargetConfigField,
)
from products.ai_observability.backend.llm.errors import AuthenticationError, RetryableRateLimitError
from products.ai_observability.backend.models.evaluation_config import EvaluationConfig
from products.ai_observability.backend.models.evaluation_configs import validate_target_config
from products.ai_observability.backend.models.evaluation_reports import EvaluationReport
from products.ai_observability.backend.models.evaluations import Evaluation
from products.ai_observability.backend.models.model_configuration import LLMModelConfiguration
from products.ai_observability.backend.models.provider_keys import LLMProviderKey

_DEFAULT_MODEL_CONFIGURATION = {
    "provider": "openai",
    "model": "gpt-5-mini",
    "provider_key_id": None,
}


def _setup_team():
    org = Organization.objects.create(name="test")
    project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=org)
    team = Team.objects.create(
        id=project.id,
        project=project,
        organization=org,
        api_token=str(uuid4()),
        test_account_filters=[
            {
                "key": "email",
                "value": "@posthog.com",
                "operator": "not_icontains",
                "type": "person",
            }
        ],
        has_completed_onboarding_for={"product_analytics": True},
    )
    User.objects.create_and_join(org, "test-evaluations@posthog.com", "testpassword123")
    return team


class TestNumericEvaluationSerializer(SimpleTestCase):
    @parameterized.expand([("min", 0), ("passing_rule", {"operator": "gte", "threshold": 7})])
    def test_boolean_patch_rejects_numeric_settings(self, key: str, value: object) -> None:
        evaluation = Evaluation(
            evaluation_type="hog", evaluation_config={"source": "return true;"}, output_type="boolean", output_config={}
        )
        serializer = EvaluationSerializer(instance=evaluation, data={"output_config": {key: value}}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn(key, str(serializer.errors))

    def test_preview_validates_numeric_config(self):
        serializer = HogRequestSerializer(
            data={"source": "return 0;", "output_type": "numeric", "output_config": {"min": 0, "allows_na": True}}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["output_type"], "numeric")
        self.assertTrue(serializer.validated_data["allows_na"])

    def test_preview_validates_categorical_config(self):
        output_config = {
            "options": [{"key": "resolved", "label": "Resolved"}],
            "selection_mode": "multiple",
            "allows_na": True,
        }
        serializer = HogRequestSerializer(
            data={"source": "return [];", "output_type": "categorical", "output_config": output_config}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["output_config"], output_config)

    @parameterized.expand([({"min": 10, "max": 0},), ([],), ("invalid",), (1,), (True,), (None,)])
    def test_preview_rejects_invalid_numeric_config(self, output_config: object) -> None:
        serializer = HogRequestSerializer(
            data={"source": "return 0;", "output_type": "numeric", "output_config": output_config}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("output_config", serializer.errors)

    def test_patch_can_clear_rule_without_clearing_bounds(self):
        evaluation = Evaluation(
            evaluation_type="hog",
            evaluation_config={"source": "return 0;"},
            output_type="numeric",
            output_config={"min": 0, "max": 10, "passing_rule": {"operator": "gte", "threshold": 7}},
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        data = serializer.validate({"output_config": {"passing_rule": None}})
        self.assertEqual(data["output_config"], {"min": 0, "max": 10, "allows_na": False})

    def test_existing_boolean_cannot_change_to_numeric(self):
        evaluation = Evaluation(
            evaluation_type="hog", evaluation_config={"source": "return true;"}, output_type="boolean", output_config={}
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        with self.assertRaises(ValidationError):
            serializer.validate({"output_type": "numeric"})


class TestModelConfigurationSerializer(SimpleTestCase):
    @parameterized.expand([([],), ("invalid",), (1,), (True,), (None,)])
    def test_patch_rejects_non_object_evaluation_config(self, config: object) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Check the response."},
            output_type="boolean",
            output_config={},
        )
        serializer = EvaluationSerializer(instance=evaluation, data={"evaluation_config": config}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn("evaluation_config", serializer.errors)

    @parameterized.expand(
        [
            ({"judge_method": "llm"}, {}, {"judge_method": "llm"}),
            ({"judge_method": "decision"}, {}, {"judge_method": "decision"}),
            ({"judge_method": "llm"}, {"judge_method": None}, {}),
            ({"judge_method": "decision"}, {"judge_method": "llm"}, {"judge_method": "llm"}),
            ({}, {}, {}),
            ({"include_media": False}, {}, {"include_media": False}),
            ({"include_media": False}, {"include_media": True}, {"include_media": True}),
        ]
    )
    def test_prompt_patch_preserves_saved_choices_unless_explicitly_changed(
        self, saved: dict[str, object], patch_config: dict[str, object], expected_method: dict[str, object]
    ) -> None:
        stored_config = {"prompt": "Check the response.", **saved}
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config=stored_config.copy(),
            output_type="boolean",
            output_config={},
            model_configuration=LLMModelConfiguration(provider="openrouter", model="example/dual-model"),
        )
        serializer = EvaluationSerializer(
            instance=evaluation,
            data={"evaluation_config": {"prompt": "Check clarity.", **patch_config}},
            partial=True,
            context={"get_team": lambda: Mock(id=1)},
        )
        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
                return_value={"example/dual-model": ["text", "decisions"]},
            ) as catalogue,
        ):
            self.assertTrue(serializer.is_valid(), serializer.errors)
        if not patch_config:
            catalogue.assert_not_called()
        self.assertEqual(
            serializer.validated_data["evaluation_config"], {"prompt": "Check clarity.", **expected_method}
        )
        self.assertEqual(evaluation.evaluation_config, stored_config)

    @parameterized.expand(
        [
            ("prompt_patch_keeps_level", {}, {"reasoning_level": "high"}),
            ("explicit_null_clears_level", {"evaluation_config": {"reasoning_level": None}}, {}),
            ("level_change", {"evaluation_config": {"reasoning_level": "minimal"}}, {"reasoning_level": "minimal"}),
            (
                "model_change_drops_unsupported_level",
                {"model_configuration": {"provider": "gemini", "model": "gemini-2.5-flash"}},
                {},
            ),
            (
                "explicit_level_on_unsupported_model_rejected",
                {
                    "model_configuration": {"provider": "gemini", "model": "gemini-2.5-flash"},
                    "evaluation_config": {"reasoning_level": "high"},
                },
                None,
            ),
            (
                "openai_reasoning_model_accepted",
                {"model_configuration": {"provider": "openai", "model": "gpt-5-mini"}},
                {"reasoning_level": "high"},
            ),
        ]
    )
    def test_reasoning_level_patch(
        self, _name: str, patch_data: dict[str, Any], expected_level: dict[str, str] | None
    ) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Check the response.", "reasoning_level": "high"},
            output_type="boolean",
            output_config={},
            model_configuration=LLMModelConfiguration(provider="anthropic", model="claude-haiku-5-5"),
        )
        data = {**patch_data}
        data["evaluation_config"] = {"prompt": "Check clarity.", **patch_data.get("evaluation_config", {})}
        serializer = EvaluationSerializer(
            instance=evaluation, data=data, partial=True, context={"get_team": lambda: Mock(id=1)}
        )
        # Avoid key resolution: this test checks the configuration boundary.
        with patch.object(serializer, "_validate_re_enable"), patch.object(serializer, "_validate_can_run"):
            valid = serializer.is_valid()
        if expected_level is None:
            self.assertFalse(valid)
            self.assertIn("evaluation_config", serializer.errors)
            return
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(serializer.validated_data["evaluation_config"], {"prompt": "Check clarity.", **expected_level})

    @parameterized.expand([("llm",), ("decision",)])
    def test_switch_to_sentiment_ignores_stored_judge_method(self, method: str) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Check the response.", "judge_method": method, "reasoning_level": "high"},
            output_type="boolean",
            output_config={},
            model_configuration=LLMModelConfiguration(provider="openrouter", model="example/model"),
        )
        serializer = EvaluationSerializer(
            instance=evaluation,
            data={"evaluation_type": "sentiment", "output_type": "sentiment", "model_configuration": None},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["evaluation_config"], {"source": "user_messages"})
        self.assertIsNone(serializer.validated_data["model_configuration"])

    @parameterized.expand([("llm",), ("decision",)])
    def test_explicit_judge_method_requires_a_model_for_a_legacy_evaluation(self, method: str) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Check the response."},
            output_type="boolean",
            output_config={},
            model_configuration=None,
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        with self.assertRaises(ValidationError) as error:
            serializer.validate({"evaluation_config": {"prompt": "Check the response.", "judge_method": method}})
        self.assertIn("model_configuration", error.exception.detail)

    @parameterized.expand(
        [
            ("legacy_dual", None, "openrouter", ["text", "decisions"], False),
            ("legacy_decision", None, "openrouter", ["decisions"], True),
            ("dual_chat", "llm", "openrouter", ["text", "decisions"], False),
            ("dual_decision", "decision", "openrouter", ["text", "decisions"], True),
            ("chat_only", "llm", "openai", ["text"], False),
            ("unsupported_decision", "decision", "openai", ["text"], None),
            ("custom_chat", "llm", "system_one", ["decisions"], None),
            ("decision_only_chat", "llm", "openrouter", ["decisions"], None),
            ("openai_decision", "decision", "openai", ["text"], True, "gpt-6-luna"),
            ("openai_legacy", None, "openai", ["text"], False, "gpt-6-luna"),
            ("openai_chat", "llm", "openai", ["text"], False, "gpt-6-luna"),
        ]
    )
    def test_judge_method_matches_model_capabilities(
        self,
        _name: str,
        method: str | None,
        provider: str,
        modalities: list[str],
        expected: bool | None,
        model: str = "example/model",
    ) -> None:
        config = {"prompt": "Check the response."}
        if method:
            config["judge_method"] = method
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config=config,
            output_type="boolean",
            output_config={},
            model_configuration=LLMModelConfiguration(provider=provider, model=model),
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True, context={"get_team": lambda: Mock(id=1)})
        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
                return_value={"example/model": modalities},
            ),
        ):
            if expected is None:
                with self.assertRaises(ValidationError):
                    serializer.validate({"evaluation_config": config, "enabled": True})
            else:
                data = {"evaluation_config": config, "enabled": True}
                self.assertEqual(serializer._uses_decision_model(data), expected)
                # Avoid key resolution: this test checks the configuration boundary.
                with patch.object(serializer, "_validate_re_enable"), patch.object(serializer, "_validate_can_run"):
                    validated = serializer.validate(data)
                self.assertEqual(validated["evaluation_config"], config)

    def test_judge_method_change_validates_the_stored_model(self) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Check the response."},
            output_type="boolean",
            output_config={},
            model_configuration=LLMModelConfiguration(provider="openai", model="example/chat-model"),
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        with self.assertRaises(ValidationError):
            serializer.validate({"evaluation_config": {"prompt": "Check the response.", "judge_method": "decision"}})

    @parameterized.expand([("single", 1, False), ("single", 2, True), ("multiple", 1, True)])
    def test_openai_category_question_matches_the_native_option_limits(
        self, mode: str, count: int, valid: bool
    ) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Classify the reply.", "judge_method": "decision"},
            output_type="categorical",
            output_config={},
            model_configuration=LLMModelConfiguration(provider="openai", model="gpt-6-luna"),
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True, context={"get_team": lambda: Mock(id=1)})
        config = {
            "selection_mode": mode,
            "options": [{"key": f"option_{i}", "label": f"Option {i}"} for i in range(count)],
        }
        if valid:
            assert serializer.validate({"output_config": config})["output_config"]["selection_mode"] == mode
        else:
            with self.assertRaises(ValidationError) as error:
                serializer.validate({"output_config": config})
            assert "at least two options" in str(error.exception)

    @parameterized.expand([("boolean", {}), ("categorical", {}), ("numeric", {"min": 0, "max": 10})])
    def test_system_one_supports_evaluation_output_types(
        self, output_type: str, output_config: dict[str, float]
    ) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Score quality"},
            output_type=output_type,
            output_config=output_config,
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        data = {"model_configuration": {"provider": "system_one", "model": "typesafe/jev-1.13"}}
        with patch.object(serializer, "_validate_chat_model"):
            self.assertEqual(serializer.validate(data), data)

    @parameterized.expand([({},), ({"min": 0},), ({"max": 10},), ({"min": 1, "max": 1},)])
    def test_system_one_requires_numeric_bounds_on_model_change(self, output_config: dict[str, float]) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Score quality"},
            output_type="numeric",
            output_config=output_config,
        )
        serializer = EvaluationSerializer(instance=evaluation, partial=True)
        with (
            patch.object(serializer, "_validate_chat_model"),
            self.assertRaisesMessage(ValidationError, "minimum score below the maximum"),
        ):
            serializer.validate({"model_configuration": {"provider": "system_one", "model": "custom-model"}})

    @parameterized.expand([("system_one", False), ("openrouter", False), ("openai", True)])
    def test_clearing_numeric_bounds_depends_on_provider(self, provider: str, valid: bool) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Score quality"},
            output_type="numeric",
            output_config={"min": 0, "max": 10},
            model_configuration=LLMModelConfiguration(provider=provider, model="typesafe/jev-1.13"),
        )
        serializer = EvaluationSerializer(
            instance=evaluation,
            data={"output_config": {"max": None}},
            partial=True,
            context={"get_team": lambda: Mock(id=1)},
        )
        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
                return_value={"typesafe/jev-1.13": ["decisions"]},
            ),
        ):
            self.assertEqual(serializer.is_valid(), valid, serializer.errors)
        if valid:
            self.assertEqual(serializer.validated_data["output_config"]["min"], 0)
        else:
            self.assertIn("output_config", serializer.errors)

    @parameterized.expand(
        [
            ({"name": "Updated judge"}, True),
            ({"enabled": False}, True),
            ({"output_config": {"max": None}}, False),
            ({"model_configuration": {"provider": "openrouter", "model": "openai/gpt-4o"}}, False),
            ({"enabled": True}, False),
        ]
    )
    def test_openrouter_catalogue_outage_only_blocks_model_validation(
        self, data: dict[str, object], valid: bool
    ) -> None:
        evaluation = Evaluation(
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Score quality"},
            enabled=True,
            output_type="numeric",
            output_config={"min": 0, "max": 10},
            model_configuration=LLMModelConfiguration(provider="openrouter", model="typesafe/jev-1.13"),
        )
        serializer = EvaluationSerializer(
            instance=evaluation, data=data, partial=True, context={"get_team": lambda: Mock(id=1)}
        )
        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities", return_value=None
            ) as catalogue,
        ):
            self.assertEqual(serializer.is_valid(), valid, serializer.errors)
        if valid:
            for field, value in data.items():
                if field in ("name", "enabled"):
                    self.assertEqual(serializer.validated_data[field], value)
                    catalogue.assert_not_called()
        else:
            self.assertIn("Try again", str(serializer.errors["model_configuration"]))

    @parameterized.expand(
        [
            ("missing_key", "example-judge-v1", None, False),
            ("custom_model", "other-model", str(uuid4()), True),
            ("configured", "example-judge-v1", str(uuid4()), True),
        ]
    )
    def test_system_one_requires_explicit_key(self, _name: str, model: str, key_id: str | None, valid: bool) -> None:
        serializer = ModelConfigurationSerializer(
            data={"provider": "system_one", "model": model, "provider_key_id": key_id}
        )
        self.assertEqual(serializer.is_valid(), valid, serializer.errors)

    @parameterized.expand(
        [
            ("missing_provider", {"model": "gpt-5-mini"}, "provider"),
            ("missing_model", {"provider": "openai"}, "model"),
        ]
    )
    def test_partial_update_requires_complete_configuration(
        self, _name: str, data: dict[str, str], missing_field: str
    ) -> None:
        serializer = ModelConfigurationSerializer(data=data, partial=True)

        self.assertFalse(serializer.is_valid())
        self.assertEqual(serializer.errors[missing_field][0].code, "required")


class TestTargetConfigFieldSchema(SimpleTestCase):
    def test_schema_is_one_object_with_an_optional_strategy(self) -> None:
        schema = get_override(_TargetConfigField(), "field")
        self.assertNotIn("oneOf", schema)
        self.assertNotIn("strategy", schema.get("required", []))
        self.assertEqual(schema["properties"]["strategy"]["enum"], ["fixed_window", "inactivity"])

    def test_no_field_declares_a_default(self) -> None:
        """window_seconds/quiet_period_seconds/max_age_seconds have no single correct default: it
        depends on `target`, which lives outside this schema. A `default` here would regenerate as
        a zod `.default(...)` that materializes the wrong target's value before the request ever
        reaches `validate_target_config`, which is exactly how session evals got trace timings.
        """
        schema = get_override(_TargetConfigField(), "field")
        for field_name, field_schema in schema["properties"].items():
            self.assertNotIn("default", field_schema, field_name)


class TestEvaluationConfigsApi(APIBaseTest):
    @parameterized.expand([("on_create", True), ("on_first_passing_rule", False)])
    def test_default_report_stays_off_without_ai_approval(self, _name: str, create_with_rule: bool) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        url = f"/api/environments/{self.team.id}/evaluations/"
        rule = {"operator": "gte", "threshold": 7}
        response = self.client.post(
            url,
            {
                "name": "Response score",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return 7;"},
                "output_type": "numeric",
                "output_config": {"min": 0, "max": 10, **({"passing_rule": rule} if create_with_rule else {})},
                "enabled": True,
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        evaluation_id = response.json()["id"]
        if not create_with_rule:
            self.assertFalse(EvaluationReport.objects.filter(evaluation_id=evaluation_id).exists())
            response = self.client.patch(f"{url}{evaluation_id}/", {"output_config": {"passing_rule": rule}})
            self.assertEqual(response.status_code, 200, response.json())
        self.assertFalse(EvaluationReport.objects.get(evaluation_id=evaluation_id).enabled)

    @parameterized.expand(
        [
            (output_type, enabled, frequency)
            for output_type in ("numeric", "categorical")
            for enabled, frequency in [(True, "scheduled"), (False, "scheduled"), (True, "every_n")]
        ]
    )
    def test_passing_rule_controls_report_creation_and_scheduling(
        self, output_type: str, enabled: bool, frequency: str
    ) -> None:
        output_config = (
            {"min": 0, "max": 10}
            if output_type == "numeric"
            else {"options": [{"key": "resolved", "label": "Resolved"}]}
        )
        rule = {"operator": "gte", "threshold": 7} if output_type == "numeric" else {"categories": ["resolved"]}
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Response score",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return 0;"},
                "output_type": output_type,
                "output_config": output_config,
                "enabled": enabled,
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        evaluation = Evaluation.objects.get(id=response.json()["id"])
        self.assertFalse(EvaluationReport.objects.filter(evaluation=evaluation).exists())
        url = f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/"
        response = self.client.patch(url, {"output_config": {"passing_rule": rule}})
        self.assertEqual(response.status_code, 200, response.json())
        self.assertTrue(output_config.items() <= response.json()["output_config"].items())
        report = EvaluationReport.objects.get(evaluation=evaluation)
        self.assertEqual(EvaluationReport.objects.deliverable().filter(id=report.id).exists(), enabled)
        if not enabled:
            response = self.client.patch(url, {"enabled": True})
            self.assertEqual(response.status_code, 200, response.json())
        self.assertTrue(EvaluationReport.objects.deliverable().filter(id=report.id).exists())
        response = self.client.patch(url, {"output_config": {"passing_rule": None}})
        self.assertEqual(response.status_code, 200, response.json())
        self.assertFalse(EvaluationReport.objects.reportable().filter(id=report.id).exists())
        old_delivery = timezone.now() - timedelta(days=90)
        EvaluationReport.objects.filter(id=report.id).update(
            frequency=frequency,
            rrule="FREQ=DAILY",
            starts_at=old_delivery,
            last_delivered_at=old_delivery,
            next_delivery_date=old_delivery + timedelta(days=1),
        )
        resumed_at = timezone.now()
        response = self.client.patch(url, {"output_config": {"passing_rule": rule}})
        self.assertEqual(response.status_code, 200, response.json())
        report.refresh_from_db()
        self.assertIsNone(report.last_delivered_at)
        if frequency == "scheduled":
            assert report.next_delivery_date is not None
            self.assertGreater(report.next_delivery_date, resumed_at)
            self.assertEqual(report.starts_at, old_delivery)
        else:
            assert report.starts_at is not None
            self.assertGreaterEqual(report.starts_at, resumed_at)
            self.assertIsNone(report.next_delivery_date)
        response = self.client.patch(url, {"output_type": "boolean"})
        self.assertEqual(response.status_code, 400)

    @parameterized.expand([({"name": "Renamed"},), ({"enabled": False},), ({"deleted": True},)])
    def test_edit_does_not_create_report_for_existing_evaluation(self, patch: dict) -> None:
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Existing evaluation",
            evaluation_type="hog",
            evaluation_config={"source": "return true;"},
            output_type="boolean",
            enabled=True,
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/evaluations/{evaluation.id}/", patch)
        self.assertEqual(response.status_code, 200, response.json())
        self.assertFalse(EvaluationReport.objects.filter(evaluation=evaluation).exists())

    def _create_configured_llm_judge(self) -> tuple[Evaluation, LLMModelConfiguration]:
        model_configuration = LLMModelConfiguration.objects.create(
            team=self.team, provider="openai", model="gpt-5-mini"
        )
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Judge",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test"},
            output_type="boolean",
            model_configuration=model_configuration,
            created_by=self.user,
        )
        return evaluation, model_configuration

    def test_unauthenticated_user_cannot_access_evaluation_configs(self):
        self.client.logout()
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @parameterized.expand(
        [
            ("openai", "gpt-5-mini", None, None),
            ("openai", "gpt-5-mini", "llm", None),
            ("system_one", "example-judge-v1", None, 0.35),
            ("system_one", "example-judge-v1", "decision", 0.8),
        ]
    )
    def test_can_create_evaluation_config(
        self, provider: str, model: str, judge_method: str | None, threshold: float | None
    ) -> None:
        config = {"prompt": "Test prompt"}
        if judge_method:
            config["judge_method"] = judge_method
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider=provider,
            name="Active Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        if provider == "openai":
            EvaluationConfig.objects.create(team=self.team, active_provider_key=key)
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Test Evaluation",
                "description": "Test Description",
                "enabled": True,
                "evaluation_type": "llm_judge",
                "model_configuration": {"provider": provider, "model": model, "provider_key_id": str(key.id)}
                if provider == "system_one"
                else _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": config,
                "output_type": "boolean",
                "output_config": {"decision_threshold": threshold} if threshold is not None else {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Evaluation.objects.count(), 1)

        evaluation_config = Evaluation.objects.first()
        assert evaluation_config is not None
        self.assertEqual(evaluation_config.name, "Test Evaluation")
        self.assertEqual(evaluation_config.description, "Test Description")
        self.assertEqual(evaluation_config.enabled, True)
        self.assertEqual(evaluation_config.evaluation_type, "llm_judge")
        self.assertEqual(evaluation_config.evaluation_config, config)
        self.assertEqual(response.data["evaluation_config"], config)
        renamed = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/",
            {"name": "Renamed evaluation"},
            format="json",
        )
        self.assertEqual(renamed.status_code, status.HTTP_200_OK)
        self.assertEqual(renamed.data["evaluation_config"], config)
        updated = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/",
            {"evaluation_config": {"prompt": "Check clarity."}},
            format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        evaluation_config.refresh_from_db()
        self.assertEqual(evaluation_config.evaluation_config, {**config, "prompt": "Check clarity."})
        if provider == "openai" and judge_method is None:
            malformed = self.client.patch(
                f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/",
                {"evaluation_config": []},
                format="json",
            )
            self.assertEqual(malformed.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(malformed.data["attr"], "evaluation_config")
        self.assertEqual(evaluation_config.output_type, "boolean")
        expected_output_config: dict[str, bool | float] = {"allows_na": False, "true_is_failure": False}
        if threshold is not None:
            expected_output_config["decision_threshold"] = threshold
        self.assertEqual(evaluation_config.output_config, expected_output_config)
        self.assertEqual(len(evaluation_config.conditions), 1)
        self.assertEqual(evaluation_config.conditions[0]["id"], "test-condition")
        self.assertEqual(evaluation_config.team, self.team)
        self.assertEqual(evaluation_config.created_by, self.user)
        self.assertEqual(evaluation_config.deleted, False)

        # The viewset auto-creates a default EvaluationReport so reports are generated
        # from the start, even before the user configures delivery targets.
        reports = EvaluationReport.objects.filter(evaluation=evaluation_config)
        self.assertEqual(reports.count(), 1)
        report = reports.first()
        assert report is not None
        self.assertEqual(report.frequency, "every_n")
        self.assertEqual(report.trigger_threshold, 100)
        self.assertTrue(report.enabled)
        self.assertFalse(report.deleted)
        self.assertEqual(report.delivery_targets, [])

    @parameterized.expand(
        [
            (
                "allows_na",
                {"allows_na": False},
                {"allows_na": False, "true_is_failure": True, "decision_threshold": 0.35},
            ),
            (
                "true_is_failure",
                {"true_is_failure": False},
                {"allows_na": True, "true_is_failure": False, "decision_threshold": 0.35},
            ),
            (
                "decision_threshold",
                {"decision_threshold": 0.8},
                {"allows_na": True, "true_is_failure": True, "decision_threshold": 0.8},
            ),
            (
                "reset_decision_threshold",
                {"decision_threshold": None},
                {"allows_na": True, "true_is_failure": True},
            ),
        ]
    )
    def test_partial_update_preserves_other_output_config_fields(
        self, _field_name: str, output_config: dict[str, bool | float | None], expected: dict[str, bool | float]
    ) -> None:
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Boolean evaluation",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            output_config={"allows_na": True, "true_is_failure": True, "decision_threshold": 0.35},
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/",
            {"output_config": output_config},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["output_config"], expected)

    def test_rejects_invalid_boolean_decision_threshold(self) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Invalid threshold",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return true"},
                "output_type": "boolean",
                "output_config": {"decision_threshold": 1.1},
                "conditions": [{"id": "test-condition", "rollout_percentage": 100, "properties": []}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "config")
        self.assertIn("decision_threshold", response.data["detail"])

    def test_target_defaults_to_generation(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Default target",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["target"], "generation")

    def test_can_create_trace_target_evaluation(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Trace target",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "trace",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["target"], "trace")
        evaluation = Evaluation.objects.get(name="Trace target")
        self.assertEqual(evaluation.target, "trace")
        self.assertEqual(evaluation.target_config, {"strategy": "fixed_window", "window_seconds": 30 * 60})
        self.assertEqual(EvaluationReport.objects.filter(evaluation=evaluation).count(), 1)

    @parameterized.expand(
        [
            ("trace", "session", {"strategy": "inactivity", "quiet_period_seconds": 3600, "max_age_seconds": 86400}),
            ("session", "trace", {"strategy": "fixed_window", "window_seconds": 1800}),
        ]
    )
    def test_changing_target_reseeds_the_settle_config(self, from_target, to_target, expected):
        evaluation = Evaluation.objects.create(
            team=self.team,
            name=f"switch {from_target} to {to_target}",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            output_config={},
            conditions=[],
            target=from_target,
            target_config=validate_target_config(from_target, {}),
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/", {"target": to_target}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["target_config"], expected)

    def test_changing_target_still_honors_an_explicit_settle_config(self):
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="switch with explicit config",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            output_config={},
            conditions=[],
            target="trace",
            target_config=validate_target_config("trace", {}),
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/",
            {
                "target": "session",
                "target_config": {"strategy": "inactivity", "quiet_period_seconds": 120, "max_age_seconds": 3600},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["target_config"],
            {"strategy": "inactivity", "quiet_period_seconds": 120, "max_age_seconds": 3600},
        )

    def test_trace_target_accepts_custom_window(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Trace custom window",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "trace",
                "target_config": {"window_seconds": 120},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["target_config"], {"strategy": "fixed_window", "window_seconds": 120})

    def test_rejects_window_below_minimum(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Trace tiny window",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "trace",
                "target_config": {"window_seconds": 5},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "target_config")

    def test_generation_target_strips_window_config(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Generation with stray config",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "generation",
                "target_config": {"window_seconds": 120},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["target_config"], {})

    def test_rejects_unknown_window_config_key(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Trace unknown key",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "trace",
                "target_config": {"window_seconds": 120, "unexpected": True},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "target_config")

    def test_create_trace_evaluation_with_inactivity_strategy(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Inactivity eval",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return true"},
                "output_type": "boolean",
                "target": "trace",
                "target_config": {"strategy": "inactivity", "quiet_period_seconds": 120},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(
            response.json()["target_config"],
            {"strategy": "inactivity", "quiet_period_seconds": 120, "max_age_seconds": 7200},
        )

    def test_inactivity_strategy_rejects_max_age_below_quiet_period(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Bad inactivity eval",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return true"},
                "output_type": "boolean",
                "target": "trace",
                "target_config": {"strategy": "inactivity", "quiet_period_seconds": 600, "max_age_seconds": 300},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "target_config")

    def test_switching_strategy_replaces_settle_config(self):
        evaluation = Evaluation.objects.create(
            name="Trace target",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            target="trace",
            target_config={"strategy": "fixed_window", "window_seconds": 30 * 60},
            team=self.team,
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/",
            {"target_config": {"strategy": "inactivity"}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["target_config"],
            {"strategy": "inactivity", "quiet_period_seconds": 300, "max_age_seconds": 7200},
        )

    def test_rejects_invalid_target(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Bad target",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "bogus",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_evaluation_rollback_when_auto_report_fails(self):
        """
        perform_create wraps the Evaluation save and the EvaluationReport auto-create in
        transaction.atomic(). If the report create raises, the evaluation must not persist.
        """
        with patch(
            "products.ai_observability.backend.api.evaluations.EvaluationReport.objects.get_or_create",
            side_effect=RuntimeError("boom"),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/evaluations/",
                {
                    "name": "Will Rollback",
                    "evaluation_type": "llm_judge",
                    "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                    "evaluation_config": {"prompt": "Test prompt"},
                    "output_type": "boolean",
                    "output_config": {},
                    "conditions": [],
                },
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(Evaluation.objects.filter(name="Will Rollback").count(), 0)
        self.assertEqual(EvaluationReport.objects.count(), 0)

    def test_can_create_sentiment_evaluation_with_default_report(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Sentiment Evaluation",
                "enabled": True,
                "evaluation_type": "sentiment",
                "evaluation_config": {},
                "output_type": "sentiment",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        evaluation = Evaluation.objects.get(id=response.data["id"])
        self.assertEqual(evaluation.evaluation_type, "sentiment")
        self.assertEqual(evaluation.evaluation_config, {"source": "user_messages"})
        self.assertEqual(evaluation.output_type, "sentiment")
        self.assertEqual(evaluation.output_config, {})
        self.assertEqual(EvaluationReport.objects.filter(evaluation=evaluation).count(), 1)

    def test_rejects_sentiment_evaluation_with_trace_target(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Sentiment over a trace",
                "evaluation_type": "sentiment",
                "evaluation_config": {},
                "output_type": "sentiment",
                "output_config": {},
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
                "target": "trace",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "target")
        self.assertEqual(Evaluation.objects.count(), 0)

    def test_rejects_sentiment_evaluation_with_session_target(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Session sentiment",
                "evaluation_type": "sentiment",
                "output_type": "sentiment",
                "evaluation_config": {"source": "user_messages"},
                "target": "session",
            },
        )
        self.assertEqual(response.status_code, 400, response.json())
        self.assertEqual(response.json()["attr"], "target")

    def test_accepts_session_target_with_session_sized_settle_config(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Session goal",
                "evaluation_type": "hog",
                "output_type": "boolean",
                "evaluation_config": {"source": "return true"},
                "target": "session",
                "target_config": {
                    "strategy": "inactivity",
                    "quiet_period_seconds": 86400,
                    "max_age_seconds": 604800,
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        self.assertEqual(
            response.json()["target_config"],
            {"strategy": "inactivity", "quiet_period_seconds": 86400, "max_age_seconds": 604800},
        )

    def test_rejects_session_sized_settle_config_on_trace_target(self):
        """The documented OpenAPI range is the union of both targets, so the server is the gate."""
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Trace goal",
                "evaluation_type": "hog",
                "output_type": "boolean",
                "evaluation_config": {"source": "return true"},
                "target": "trace",
                "target_config": {"strategy": "inactivity", "quiet_period_seconds": 86400},
            },
        )
        self.assertEqual(response.status_code, 400, response.json())
        self.assertEqual(response.json()["attr"], "target_config")

    @parameterized.expand(["generation", "trace", "session"])
    def test_test_hog_previews_every_target(self, target: str):
        """Every target an evaluation can run on must also be previewable, or the editor can only
        check the code for some of them."""
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true", "target": target},
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertIn("results", response.json())

    def test_session_preview_says_why_a_sample_is_empty(self):
        """An empty session sample is a real answer at a long quiet period, so the caller has to be
        able to tell it apart from a broken preview."""
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true", "target": "session", "target_config": {"quiet_period_seconds": 86400}},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.json())
        body = response.json()
        self.assertEqual(body["results"], [])
        # `message` is the key the trace and generation previews already use, so the editor
        # renders every target's empty sample through one path.
        self.assertIn("24 hours", body["message"])

    def test_sentiment_evaluation_rejects_model_configuration(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Sentiment Evaluation",
                "enabled": True,
                "evaluation_type": "sentiment",
                "evaluation_config": {},
                "output_type": "sentiment",
                "output_config": {},
                "model_configuration": {
                    "provider": "openai",
                    "model": "gpt-5-mini",
                    "provider_key_id": None,
                },
                "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "model_configuration")

    @parameterized.expand(
        [
            ("decision_model", "typesafe/jev-1.13", 201),
            ("decision_model_alias", "~typesafe/jev-latest", 201),
            ("chat_model", "openai/gpt-4o", 201),
            ("other_non_chat_model", "example/embedding", 400),
        ]
    )
    def test_llm_judge_creation_checks_openrouter_model_capabilities(self, _name, model, expected_status):
        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
                return_value={
                    "typesafe/jev-1.13": ["decisions"],
                    "~typesafe/jev-latest": ["decisions"],
                    "example/embedding": ["embeddings"],
                },
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/evaluations/",
                {
                    "name": "OpenRouter judge",
                    "enabled": False,
                    "evaluation_type": "llm_judge",
                    "evaluation_config": {"prompt": "Test"},
                    "output_type": "boolean",
                    "model_configuration": {"provider": "openrouter", "model": model},
                },
                format="json",
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.data["attr"], "model_configuration")
            self.assertIn("Choose a chat model or a supported decision model.", response.data["detail"])

    @parameterized.expand(
        [
            ("omitted", {}, False),
            ("null", {"model_configuration": None}, False),
            ("enabled", {"enabled": True}, False),
            # A team with no provider key has no model to pick, so it can still save the judge paused.
            ("paused", {"enabled": False}, True),
            (
                "paused_with_a_judge_method",
                {"enabled": False, "evaluation_config": {"prompt": "Test", "judge_method": "llm"}},
                True,
            ),
        ]
    )
    def test_llm_judge_creation_requires_a_model_unless_it_starts_paused(
        self, _name: str, fields: dict[str, object], created: bool
    ) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Judge without model",
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Test"},
                "output_type": "boolean",
                **fields,
            },
            format="json",
        )

        if created:
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
            evaluation = Evaluation.objects.get()
            self.assertEqual((evaluation.enabled, evaluation.model_configuration), (False, None))
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.data["attr"], "model_configuration")
            self.assertEqual(Evaluation.objects.count(), 0)

    def test_paused_judge_without_a_model_stays_editable_until_it_is_turned_on(self) -> None:
        created = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Judge without model",
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Test", "judge_method": "llm"},
                "output_type": "boolean",
                "enabled": False,
            },
            format="json",
        )
        url = f"/api/environments/{self.team.id}/evaluations/{created.json()['id']}/"

        edited = self.client.patch(url, {"output_config": {"allows_na": True}}, format="json")
        turned_on = self.client.patch(url, {"enabled": True}, format="json")

        self.assertEqual(edited.status_code, status.HTTP_200_OK, edited.json())
        self.assertEqual(turned_on.status_code, status.HTTP_400_BAD_REQUEST, turned_on.json())

    def test_configured_llm_judge_rejects_clearing_model_configuration(self) -> None:
        eval_obj, mc = self._create_configured_llm_judge()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"name": "Renamed"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertEqual(eval_obj.model_configuration_id, mc.id)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"model_configuration": None},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "model_configuration")
        eval_obj.refresh_from_db()
        self.assertEqual(eval_obj.model_configuration_id, mc.id)
        self.assertTrue(LLMModelConfiguration.objects.filter(id=mc.id).exists())

    @parameterized.expand(
        [
            ("omitted", {}, "model_configuration"),
            (
                "incomplete",
                {"model_configuration": {"provider": "openai"}},
                "model_configuration__model",
            ),
        ]
    )
    def test_switching_existing_evaluation_to_llm_judge_requires_model_configuration(
        self, _name: str, extra_payload: dict[str, object], expected_attr: str
    ) -> None:
        eval_obj = Evaluation.objects.create(
            team=self.team,
            name="Hog evaluation",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Test"},
                **extra_payload,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], expected_attr)
        eval_obj.refresh_from_db()
        self.assertEqual(eval_obj.evaluation_type, "hog")

    @parameterized.expand(
        [
            ("hog", "hog", "boolean", {"source": "return true"}),
            ("sentiment", "sentiment", "sentiment", {"source": "user_messages"}),
        ]
    )
    def test_switching_llm_judge_type_clears_model_configuration(
        self,
        _name: str,
        evaluation_type: str,
        output_type: str,
        evaluation_config: dict[str, str],
    ) -> None:
        eval_obj, mc = self._create_configured_llm_judge()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {
                "evaluation_type": evaluation_type,
                "evaluation_config": evaluation_config,
                "output_type": output_type,
                "output_config": {},
                "model_configuration": None,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertEqual(eval_obj.evaluation_type, evaluation_type)
        self.assertEqual(eval_obj.output_type, output_type)
        self.assertEqual(eval_obj.evaluation_config["source"], evaluation_config["source"])
        self.assertIsNone(eval_obj.model_configuration_id)
        self.assertFalse(LLMModelConfiguration.objects.filter(id=mc.id).exists())

    def test_db_constraint_blocks_model_config_on_non_judge_eval(self):
        # QuerySet.update() bypasses Evaluation.save(), so this exercises the DB constraint itself.
        mc = LLMModelConfiguration.objects.create(team=self.team, provider="openai", model="gpt-5-mini")
        hog_eval = Evaluation.objects.create(
            team=self.team,
            name="Hog",
            evaluation_type="hog",
            output_type="boolean",
            model_configuration=None,
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            Evaluation.objects.filter(id=hog_eval.id).update(model_configuration=mc)

    @parameterized.expand(
        [
            ("sentiment_boolean", "sentiment", "boolean", {}, {}),
            ("llm_judge_sentiment", "llm_judge", "sentiment", {"prompt": "Test prompt"}, {}),
        ]
    )
    def test_rejects_unsupported_evaluation_output_type_combinations(
        self, _name, evaluation_type, output_type, evaluation_config, output_config
    ):
        payload = {
            "name": "Unsupported Evaluation",
            "enabled": True,
            "evaluation_type": evaluation_type,
            "evaluation_config": evaluation_config,
            "output_type": output_type,
            "output_config": output_config,
            "conditions": [{"id": "test-condition", "rollout_percentage": 50, "properties": []}],
        }
        if evaluation_type == "llm_judge":
            payload["model_configuration"] = _DEFAULT_MODEL_CONFIGURATION

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "config")
        self.assertEqual(Evaluation.objects.count(), 0)

    def test_can_retrieve_list_of_evaluation_configs(self):
        Evaluation.objects.create(
            name="Evaluation 1",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Prompt 1"},
            output_type="boolean",
            output_config={},
            conditions=[{"id": "c1", "rollout_percentage": 100, "properties": []}],
            team=self.team,
            created_by=self.user,
        )
        Evaluation.objects.create(
            name="Evaluation 2",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Prompt 2"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

        evaluation_names = [evaluation["name"] for evaluation in response.data["results"]]
        self.assertIn("Evaluation 1", evaluation_names)
        self.assertIn("Evaluation 2", evaluation_names)

        # Default (non-MCP) list keeps the full payload the web UI relies on.
        first = next(e for e in response.data["results"] if e["name"] == "Evaluation 1")
        self.assertIn("evaluation_config", first)
        self.assertIn("conditions", first)
        self.assertIn("output_config", first)
        self.assertIn("model_configuration", first)
        self.assertEqual(first["evaluation_config"], {"prompt": "Prompt 1"})

    def test_list_pagination_stays_stable_when_created_at_ties(self):
        # Ids sort in the reverse of creation order, so a page walk that keeps the rows in the
        # order the scan found them fails here instead of passing by accident.
        ids = [UUID(f"0199c0de-0000-7000-8000-00000000000{index}") for index in reversed(range(4))]
        for index, evaluation_id in enumerate(ids):
            Evaluation.objects.create(
                id=evaluation_id,
                name=f"Evaluation {index}",
                evaluation_type="llm_judge",
                evaluation_config={"prompt": "Prompt"},
                output_type="boolean",
                output_config={},
                team=self.team,
                created_by=self.user,
            )
        Evaluation.objects.filter(team=self.team).update(created_at=timezone.now())
        # The index on (team, -created_at, id) hides the defect, because an index scan already
        # returns tied rows by id. Take that plan away so the sort decides the order of the ties,
        # which is what the planner does once the table is large or the filters change.
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_indexscan = off")
            cursor.execute("SET LOCAL enable_bitmapscan = off")

        paged_ids: list[str] = []
        for offset in range(0, len(ids), 2):
            response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?limit=2&offset={offset}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            paged_ids.extend(str(evaluation["id"]) for evaluation in response.data["results"])

        self.assertEqual(paged_ids, [str(evaluation_id) for evaluation_id in sorted(ids)])

    def test_can_filter_evaluations_by_evaluation_type(self):
        Evaluation.objects.create(
            name="Judge evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )
        Evaluation.objects.create(
            name="Sentiment evaluation",
            evaluation_type="sentiment",
            evaluation_config={"source": "user_messages"},
            output_type="sentiment",
            output_config={},
            team=self.team,
            created_by=self.user,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?evaluation_type=sentiment")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([evaluation["name"] for evaluation in response.data["results"]], ["Sentiment evaluation"])

    def test_mcp_list_returns_slim_payload(self):
        Evaluation.objects.create(
            name="Evaluation 1",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Prompt 1"},
            output_type="boolean",
            output_config={},
            conditions=[{"id": "c1", "rollout_percentage": 100, "properties": []}],
            team=self.team,
            created_by=self.user,
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/evaluations/",
            HTTP_X_POSTHOG_CLIENT="mcp",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        first = response.data["results"][0]
        for dropped in (
            "evaluation_config",
            "output_config",
            "conditions",
            "model_configuration",
            "created_by",
            "deleted",
        ):
            self.assertNotIn(dropped, first)
        self.assertIn("name", first)
        self.assertIn("evaluation_type", first)

    def test_can_get_single_evaluation_config(self):
        evaluation_config = Evaluation.objects.create(
            name="Test Evaluation",
            description="Test Description",
            enabled=True,
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            conditions=[{"id": "test", "rollout_percentage": 100, "properties": []}],
            team=self.team,
            created_by=self.user,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Test Evaluation")
        self.assertEqual(response.data["description"], "Test Description")
        self.assertEqual(response.data["enabled"], True)
        self.assertEqual(response.data["evaluation_type"], "llm_judge")
        self.assertEqual(response.data["evaluation_config"], {"prompt": "Test prompt"})

    def test_can_edit_evaluation_config(self):
        evaluation_config = Evaluation.objects.create(
            name="Original Name",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Original prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/",
            {
                "name": "Updated Name",
                "description": "Updated Description",
                "enabled": False,
                "evaluation_config": {"prompt": "Updated prompt"},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        evaluation_config.refresh_from_db()
        self.assertEqual(evaluation_config.name, "Updated Name")
        self.assertEqual(evaluation_config.description, "Updated Description")
        self.assertEqual(evaluation_config.enabled, False)
        self.assertEqual(evaluation_config.evaluation_config, {"prompt": "Updated prompt"})

    def test_delete_method_returns_405(self):
        evaluation_config = Evaluation.objects.create(
            name="Test Evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )

        response = self.client.delete(f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_can_search_evaluation_configs(self):
        Evaluation.objects.create(
            name="Accuracy Evaluation",
            description="Tests accuracy",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )
        Evaluation.objects.create(
            name="Performance Evaluation",
            description="Tests performance",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
        )

        # Search by name
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?search=accuracy")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["name"], "Accuracy Evaluation")

        # Search by description
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?search=performance")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["name"], "Performance Evaluation")

    def test_can_filter_by_enabled_status(self):
        Evaluation.objects.create(
            name="Enabled Evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            enabled=True,
            team=self.team,
            created_by=self.user,
        )
        Evaluation.objects.create(
            name="Disabled Evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            enabled=False,
            team=self.team,
            created_by=self.user,
        )

        # Filter for enabled only
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?enabled=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["name"], "Enabled Evaluation")

        # Filter for disabled only
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/?enabled=false")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["name"], "Disabled Evaluation")

    def test_cannot_access_other_teams_evaluation_configs(self):
        other_team = _setup_team()

        # Create evaluation config for other team
        other_evaluation = Evaluation.objects.create(
            name="Other Team Evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            team=other_team,
            created_by=self.user,
        )

        # Try to access other team's evaluation config
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{other_evaluation.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # List should not include other team's evaluation configs
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 0)

    @parameterized.expand(
        [
            ("unknown_uuid", "019f5632-6df1-0000-5093-46d18b1bc987"),
            # An agent holding the evaluation's name but not its id puts the name in the id slot. That
            # can't parse as a UUID, so without the ValidationError catch it surfaces as a 500.
            ("name_in_the_id_slot", "answer-faithfulness"),
        ]
    )
    def test_retrieving_a_missing_evaluation_says_how_to_find_a_real_id(self, _name, evaluation_id):
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{evaluation_id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn(evaluation_id, response.data["detail"])
        self.assertIn("list the project's evaluations", response.data["detail"].lower())

    def test_validation_requires_required_fields(self):
        # Missing name
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "name")

        # Missing evaluation_type
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Test Evaluation",
                "evaluation_config": {"prompt": "Test prompt"},
                "output_type": "boolean",
                "output_config": {},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "evaluation_type")

        # Empty evaluation_config should fail validation
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Test Evaluation",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {},
                "output_type": "boolean",
                "output_config": {},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "config")

    def test_invalid_hog_source_returns_400_not_500(self):
        # Malformed Hog source passes serializer config validation (non-empty source) but fails
        # to compile in the model's save(). The compile failure must surface as a 400 validation
        # error, not an unhandled 500 — `|` is the exact character that triggered this in production.
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Bad Hog Eval",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return |"},
                "output_type": "boolean",
                "output_config": {},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["attr"], "evaluation_config")
        self.assertEqual(Evaluation.objects.count(), 0)

    def test_deleted_evaluation_configs_not_returned(self):
        evaluation_config = Evaluation.objects.create(
            name="Deleted Evaluation",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "Test prompt"},
            output_type="boolean",
            output_config={},
            team=self.team,
            created_by=self.user,
            deleted=True,
        )

        # Should not appear in list
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 0)

        # Should not be accessible for retrieval
        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{evaluation_config.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_conditions_with_property_filters(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Test with Properties",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Evaluate this"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [
                    {
                        "id": "cond-1",
                        "rollout_percentage": 50,
                        "properties": [
                            {"key": "$ai_model_name", "value": "gpt-4", "operator": "exact", "type": "event"}
                        ],
                    },
                    {
                        "id": "cond-2",
                        "rollout_percentage": 100,
                        "properties": [
                            {"key": "custom_property", "value": "test_value", "operator": "exact", "type": "event"}
                        ],
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["conditions"]), 2)
        self.assertEqual(response.data["conditions"][0]["rollout_percentage"], 50)
        self.assertEqual(len(response.data["conditions"][0]["properties"]), 1)
        self.assertEqual(response.data["conditions"][0]["properties"][0]["key"], "$ai_model_name")

    @parameterized.expand(
        [
            ("select_query", "(select 1)"),
            ("global_the_runtime_does_not_have", "$virt_is_bot"),
        ]
    )
    def test_condition_that_fails_to_compile_is_rejected(self, _name, hogql_key):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Broken filter",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Evaluate this"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [
                    {"id": "cond-1", "rollout_percentage": 100, "properties": []},
                    {"id": "cond-2", "rollout_percentage": 100, "properties": [{"type": "hogql", "key": hogql_key}]},
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Condition set 2", str(response.data))
        self.assertFalse(Evaluation.objects.filter(team=self.team, name="Broken filter").exists())

    def test_patch_that_adds_a_condition_that_fails_to_compile_is_rejected(self):
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Working filter",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            conditions=[{"id": "cond-1", "rollout_percentage": 100, "properties": []}],
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/",
            {"conditions": [{"id": "cond-1", "properties": [{"type": "hogql", "key": "(select 1)"}]}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        evaluation.refresh_from_db()
        self.assertEqual(evaluation.conditions[0]["properties"], [])

    def test_unknown_condition_keys_are_dropped_and_rollout_percentage_defaults_to_100(self):
        # Regression: callers (notably MCP) previously sent `sampling_rate` instead of
        # `rollout_percentage` and the unstructured JSONField silently persisted it. The
        # dispatcher reads `rollout_percentage`, so the eval looked configured on the
        # API surface (GET echoed `sampling_rate`) but never fired.
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Typo eval",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Evaluate"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "cond-1", "sampling_rate": 100, "properties": []}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        condition = response.data["conditions"][0]
        self.assertNotIn("sampling_rate", condition)
        self.assertEqual(condition["rollout_percentage"], 100)

        stored = Evaluation.objects.get(id=response.data["id"])
        self.assertEqual(stored.conditions[0]["rollout_percentage"], 100)
        self.assertNotIn("sampling_rate", stored.conditions[0])

        get_response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{response.data['id']}/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        self.assertNotIn("sampling_rate", get_response.data["conditions"][0])
        self.assertEqual(get_response.data["conditions"][0]["rollout_percentage"], 100)

    def test_patch_condition_without_id_generates_one(self):
        instance = Evaluation.objects.create(
            team=self.team,
            name="Patched conditions",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            conditions=[{"id": "cond-1", "rollout_percentage": 50, "properties": []}],
        )
        list_url = f"/api/environments/{self.team.id}/evaluations/"

        with patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True):
            patch_response = self.client.patch(
                f"{list_url}{instance.id}/", {"conditions": [{"rollout_percentage": 100}]}, format="json"
            )
            get_response = self.client.get(f"{list_url}{instance.id}/")
            list_response = self.client.get(list_url)

        self.assertEqual(patch_response.status_code, status.HTTP_200_OK, patch_response.json())
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        self.assertTrue(get_response.data["conditions"][0]["id"])
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        listed = next(item for item in list_response.data["results"] if item["id"] == str(instance.id))
        self.assertTrue(listed["conditions"][0]["id"])

    @parameterized.expand([(-1,), (101,), (150,)])
    def test_rollout_percentage_out_of_range_rejected(self, rollout_percentage):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Out of range",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Evaluate"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "cond-1", "rollout_percentage": rollout_percentage, "properties": []}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([(0,), (100,)])
    def test_rollout_percentage_boundaries_accepted(self, rollout_percentage):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Boundary",
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "Evaluate"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "cond-1", "rollout_percentage": rollout_percentage, "properties": []}],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(response.data["conditions"][0]["rollout_percentage"], rollout_percentage)

    @parameterized.expand([(["a", "b"],), ("trace",), (5,)])
    def test_non_dict_target_config_returns_400(self, bad_config):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Bad config eval",
                "evaluation_type": "hog",
                "evaluation_config": {"source": "return true"},
                "output_type": "boolean",
                "target": "trace",
                "target_config": bad_config,
            },
        )
        self.assertEqual(response.status_code, 400)


class TestTestHogEndpoint(APIBaseTest):
    @parameterized.expand(
        [
            (None, 0, 0),
            ({"operator": "gte", "threshold": 0}, 1, 0),
            ({"operator": "gte", "threshold": 1}, 0, 1),
            ({"operator": "lte", "threshold": 1}, 1, 0),
        ]
    )
    @patch("products.ai_observability.backend.api.evaluations.report_user_action")
    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_numeric_preview_does_not_coerce_score_to_boolean(
        self, rule: dict[str, str | int] | None, passed: int, failed: int, mock_query: Mock, mock_report: Mock
    ) -> None:
        mock_query.return_value = self._mock_hogql_response()
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {
                "source": "return 0;",
                "output_type": "numeric",
                "output_config": {"min": 0, "passing_rule": rule},
            },
        )
        self.assertEqual(response.status_code, 200, response.json())
        result = response.json()["results"][0]
        self.assertEqual(result["score"], 0)
        self.assertIsNone(result["result"])
        self.assertIsNone(result["error"])
        counts = mock_report.call_args.args[2]
        self.assertEqual(counts["pass_count"], passed)
        self.assertEqual(counts["fail_count"], failed)
        self.assertEqual(counts["na_count"], 0)

    EVENT_TIMESTAMP = "2026-07-20T12:34:56Z"

    def _mock_hogql_response(self, count=1):
        from posthog.hogql.query import HogQLQueryResponse

        heavy_property_values = {
            "$ai_input": json.dumps("What is 2+2?"),
            "$ai_output": json.dumps("4"),
        }
        heavy_values = tuple(
            heavy_property_values.get(HEAVY_COLUMN_TO_PROPERTY[column_name], "") for column_name in HEAVY_COLUMN_NAMES
        )
        rows = [
            (
                str(uuid4()),
                "$ai_generation",
                {"$ai_model": "gpt-5-mini"},
                "user-1",
                self.EVENT_TIMESTAMP,
                *heavy_values,
            )
            for _ in range(count)
        ]
        return HogQLQueryResponse(
            results=rows,
            columns=["uuid", "event", "properties", "distinct_id", "timestamp", *HEAVY_COLUMN_NAMES],
        )

    @patch("products.ai_observability.backend.api.evaluations.report_user_action")
    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_test_hog_loads_ai_input_and_output(self, mock_query, mock_report_user_action):
        mock_query.return_value = self._mock_hogql_response(2)

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {
                "source": (
                    "return evaluation_events.1.output_text == '4' "
                    f"and evaluation_events.1.timestamp == '{self.EVENT_TIMESTAMP}'"
                ),
                "sample_count": 2,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 2)
        for r in results:
            self.assertIn("event_uuid", r)
            self.assertEqual(r["sample_id"], r["event_uuid"])
            self.assertEqual(r["sample_type"], "generation")
            self.assertIn("result", r)
            self.assertIn("reasoning", r)
            self.assertIn("error", r)
            self.assertTrue(r["result"])
            self.assertIsNone(r["error"])
            self.assertEqual(r["input_preview"], "What is 2+2?")
            self.assertEqual(r["output_preview"], "4")

        query = mock_query.call_args.kwargs["query"]
        self.assertEqual(mock_query.call_args.kwargs["user"], self.user)
        self.assertEqual(query.select_from.table.chain, ["posthog", "ai_events"])
        self.assertEqual(query.select[4].chain, ["timestamp"])
        self.assertEqual([field.chain for field in query.select[5:]], [[name] for name in HEAVY_COLUMN_NAMES])
        self.assertFalse(mock_report_user_action.call_args.args[2]["no_events"])

    def test_test_hog_compilation_error(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "let ok := true\nthis is not valid hog {{{{"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Compilation error on line 2", response.json()["error"])
        self.assertNotIn("ErrorDetail", response.json()["error"])

    @parameterized.expand([({"source": ""},), ({"source": "return 0;", "output_config": []},)])
    def test_test_hog_invalid_request_rejected(self, payload: dict) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            payload,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_test_hog_no_events(self, mock_query):
        mock_query.return_value = self._mock_hogql_response(0)

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])
        self.assertIn("message", response.json())

    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_test_hog_handles_runtime_error(self, mock_query):
        mock_query.return_value = self._mock_hogql_response(1)

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return 42"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0]["result"])
        self.assertIn("Must return boolean", results[0]["error"])

    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_test_hog_uses_null_safe_comparisons(self, mock_query):
        mock_query.return_value = self._mock_hogql_response(1)

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return properties.missing <= 1.0"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["result"])
        self.assertIsNone(results[0]["error"])

    @patch("products.ai_observability.backend.api.evaluations.run_hog_eval_over_recent_traces")
    @patch("posthog.hogql_queries.ai.ai_table_resolver.execute_hogql_query")
    def test_test_hog_trace_target_evaluates_whole_traces(self, mock_query, mock_run_over_traces):
        # A trace-target request must run the trace path (whole-trace globals), not the
        # generation query — the gap this endpoint used to have.
        from posthog.temporal.ai_observability.run_trace_evaluation import TraceHogTestResult

        mock_run_over_traces.return_value = [
            TraceHogTestResult(
                trace_id="trace-1",
                verdict=True,
                reasoning="ok",
                error=None,
                input_preview="hello",
                output_preview="world",
            )
        ]

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {
                "source": "return target.type == 'trace'",
                "target": "trace",
                "target_config": {"window_seconds": 120},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_run_over_traces.call_args.kwargs["window_seconds"], 120)
        self.assertEqual(mock_run_over_traces.call_args.kwargs["user"], self.user)
        # The generation query path must not run for a trace target.
        mock_query.assert_not_called()
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["sample_id"], "trace-1")
        self.assertEqual(results[0]["sample_type"], "trace")
        self.assertIsNone(results[0]["event_uuid"])
        self.assertEqual(results[0]["trace_id"], "trace-1")
        self.assertTrue(results[0]["result"])

    @patch("products.ai_observability.backend.api.evaluations.run_hog_eval_over_recent_traces")
    def test_test_hog_trace_target_no_traces(self, mock_run_over_traces):
        mock_run_over_traces.return_value = []

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true", "target": "trace"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])
        self.assertIn("traces", response.json()["message"])


class TestEvaluationSamplePreviews(ClickhouseTestMixin, APIBaseTest):
    """The create page's previews against real ai_events rows: which units they pick and how they run."""

    def setUp(self) -> None:
        super().setUp()
        # Two hours back, so every target's default settle window has elapsed. Unit b is an hour older, so the
        # second copy of unit a's generation sorts ahead of it.
        timestamp = timezone.now() - timedelta(hours=2)
        self.units = {
            name: {
                "generation": _create_event(
                    team=self.team,
                    event="$ai_generation",
                    distinct_id="user-1",
                    timestamp=timestamp - timedelta(hours=age_hours),
                    properties={
                        "$ai_model": f"model-{name}",
                        "$ai_trace_id": f"trace-{name}",
                        "$ai_session_id": f"session-{name}",
                        "$ai_input": [{"role": "user", "content": f"Question {name}"}],
                        "$ai_output_choices": [{"role": "assistant", "content": f"Answer {name}"}],
                    },
                ),
                "trace": f"trace-{name}",
                "session": f"session-{name}",
            }
            for name, age_hours in (("a", 0), ("b", 1))
        }
        # At-least-once ingestion can store a generation twice; every preview must still count it once.
        _create_event(
            team=self.team,
            event="$ai_generation",
            event_uuid=self.units["a"]["generation"],
            distinct_id="user-1",
            timestamp=timestamp,
            properties={
                "$ai_model": "model-a",
                "$ai_trace_id": "trace-a",
                "$ai_session_id": "session-a",
                "$ai_input": [{"role": "user", "content": "Question a"}],
                "$ai_output_choices": [{"role": "assistant", "content": "Answer a"}],
            },
        )
        flush_persons_and_events()

    @staticmethod
    def _conditions(model: str | None, rollout_percentage: float = 100) -> list[dict[str, Any]]:
        # No id: previews accept condition sets that were never saved.
        return [
            {
                "rollout_percentage": rollout_percentage,
                "properties": [{"key": "$ai_model", "value": model, "operator": "exact", "type": "event"}]
                if model
                else [],
            }
        ]

    @parameterized.expand(
        [
            (target, *case)
            for target in ("generation", "trace", "session")
            for case in (
                ("model-a", 100, ["a"]),
                ("model-a", 0, []),
                # Unit a's generation is stored twice. A copy counted as a row would push unit b out.
                (None, 100, ["a", "b"]),
            )
        ],
    )
    def test_sample_traffic_returns_only_units_the_scheduler_would_run(
        self, target: str, model: str | None, rollout: int, expected: list[str]
    ) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/sample_traffic/",
            {"target": target, "conditions": self._conditions(model, rollout)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        results = response.json()["results"]
        self.assertEqual([result["sample_id"] for result in results], [self.units[name][target] for name in expected])
        self.assertEqual([result["trace_id"] for result in results], [f"trace-{name}" for name in expected])
        self.assertEqual([result["input_preview"] for result in results], [f"Question {name}" for name in expected])
        self.assertEqual([result["output_preview"] for result in results], [f"Answer {name}" for name in expected])

    @parameterized.expand(
        [(endpoint, rollout) for endpoint in ("sample_traffic", "test_on_sample") for rollout in ("invalid", 150)]
    )
    def test_previews_reject_a_malformed_rollout(self, endpoint: str, rollout: str | int) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/{endpoint}/",
            {
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Is the answer correct?"},
                "conditions": [{"id": "set-1", "rollout_percentage": rollout, "properties": []}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())

    @parameterized.expand(["generation", "trace", "session"])
    def test_test_hog_runs_pinned_units_even_outside_the_conditions(self, target: str) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {
                "source": "return true",
                "target": target,
                "conditions": self._conditions("model-b"),
                "sample_ids": [self.units["a"][target], "unknown-unit"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        results = response.json()["results"]
        self.assertEqual([result["sample_id"] for result in results], [self.units["a"][target]])
        self.assertTrue(results[0]["result"])

    @parameterized.expand(["generation", "trace", "session"])
    def test_test_hog_reaches_pinned_units_older_than_the_sampling_lookback(self, target: str) -> None:
        # Older than the 7-day sampling lookback, but inside the 30-day ai_events retention.
        old_generation = _create_event(
            team=self.team,
            event="$ai_generation",
            distinct_id="user-1",
            timestamp=timezone.now() - timedelta(days=20),
            properties={
                "$ai_model": "model-old",
                "$ai_trace_id": "trace-old",
                "$ai_session_id": "session-old",
                "$ai_input": [{"role": "user", "content": "Question old"}],
                "$ai_output_choices": [{"role": "assistant", "content": "Answer old"}],
            },
        )
        flush_persons_and_events()
        old_unit = {"generation": old_generation, "trace": "trace-old", "session": "session-old"}[target]

        pinned = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true", "target": target, "sample_ids": [old_unit]},
            format="json",
        )
        sampled = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_hog/",
            {"source": "return true", "target": target, "conditions": self._conditions("model-old")},
            format="json",
        )

        self.assertEqual(pinned.status_code, status.HTTP_200_OK, pinned.json())
        self.assertEqual([result["sample_id"] for result in pinned.json()["results"]], [old_unit])
        self.assertTrue(pinned.json()["results"][0]["result"])
        self.assertEqual(sampled.status_code, status.HTTP_200_OK, sampled.json())
        self.assertEqual(sampled.json()["results"], [])

    @parameterized.expand(
        [
            ("verdict", None, True, None),
            ("bad_key", AuthenticationError("401"), None, "API key is invalid or has been deleted."),
            ("rate_limited", RetryableRateLimitError("Rate limit exceeded"), None, "Rate limit exceeded"),
        ]
    )
    @patch("products.ai_observability.backend.api.evaluations.report_user_action")
    @patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client")
    def test_test_on_sample_runs_the_judge_on_the_team_key(
        self,
        _name: str,
        provider_error: Exception | None,
        expected_result: bool | None,
        expected_error: str | None,
        mock_client_class: Mock,
        mock_report: Mock,
    ) -> None:
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="team key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
        )
        complete = mock_client_class.return_value.complete
        if provider_error is None:
            complete.return_value = Mock(
                parsed=BooleanEvalResult(verdict=True, reasoning="Answered the question"),
                usage=Mock(input_tokens=10, output_tokens=5, total_tokens=15),
            )
        else:
            complete.side_effect = provider_error

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_on_sample/",
            {
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Is the answer correct?"},
                "model_configuration": {"provider": "openai", "model": "gpt-5-mini", "provider_key_id": str(key.id)},
                "sample_ids": [self.units["a"]["generation"]],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        [row] = response.json()["results"]
        self.assertEqual(row["sample_id"], self.units["a"]["generation"])
        self.assertEqual(row["input_preview"], "Question a")
        self.assertEqual(row["result"], expected_result)
        self.assertEqual(row["error"], expected_error)
        self.assertIn("Question a", complete.call_args.args[0].messages[0]["content"])
        self.assertEqual(mock_report.call_args.args[1], "llma evaluation tested on sample")
        self.assertEqual(mock_report.call_args.args[2]["error_count"], 0 if provider_error is None else 1)
        self.assertFalse(Evaluation.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [
            ("trace", "posthog.temporal.ai_observability.run_trace_evaluation.fetch_trace_for_evaluation"),
            ("session", "posthog.temporal.ai_observability.run_session_evaluation.fetch_session_for_evaluation"),
        ]
    )
    @patch("posthog.temporal.ai_observability.evaluation_llm_judge.Client")
    def test_test_on_sample_reads_a_trace_or_session_as_the_requesting_user(
        self, target: str, fetch_path: str, mock_client_class: Mock
    ) -> None:
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="team key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
        )
        mock_client_class.return_value.complete.return_value = Mock(
            parsed=BooleanEvalResult(verdict=True, reasoning="Answered the question"),
            usage=Mock(input_tokens=10, output_tokens=5, total_tokens=15),
        )

        slots_path = "products.ai_observability.backend.api.evaluations.query_concurrency_slots"
        with (
            patch(fetch_path, wraps=import_string(fetch_path)) as fetch,
            patch(slots_path, wraps=import_string(slots_path)) as slots,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/evaluations/test_on_sample/",
                {
                    "evaluation_type": "llm_judge",
                    "evaluation_config": {"prompt": "Is the answer correct?"},
                    "model_configuration": {
                        "provider": "openai",
                        "model": "gpt-5-mini",
                        "provider_key_id": str(key.id),
                    },
                    "target": target,
                    "sample_ids": [self.units["a"][target]],
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        [row] = response.json()["results"]
        self.assertEqual((row["sample_id"], row["result"], row["outcome"]), (self.units["a"][target], True, "pass"))
        self.assertEqual(fetch.call_args.kwargs["user"], self.user)
        self.assertEqual(slots.call_count, 2)

    @patch("products.ai_observability.backend.logic.evaluations.preview_units.load_generation_events")
    @patch("products.ai_observability.backend.logic.evaluations.preview_units.run_generation_llm_judge")
    def test_test_on_sample_refuses_a_second_test_while_one_runs(self, mock_judge: Mock, mock_load: Mock) -> None:
        key = LLMProviderKey.objects.create(
            team=self.team, provider="openai", name="team key", state=LLMProviderKey.State.OK, encrypted_config={}
        )
        cache.set(f"llma_eval_judge_test_running:{self.user.pk}", True)
        self.addCleanup(cache.delete, f"llma_eval_judge_test_running:{self.user.pk}")

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_on_sample/",
            {
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Is the answer correct?"},
                "model_configuration": {"provider": "openai", "model": "gpt-5-mini", "provider_key_id": str(key.id)},
                "sample_ids": [self.units["a"]["generation"]],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS, response.json())
        mock_judge.assert_not_called()
        mock_load.assert_not_called()

    @patch("products.ai_observability.backend.logic.evaluations.preview_units.run_generation_llm_judge")
    def test_test_on_sample_rejects_a_key_from_another_provider(self, mock_judge: Mock) -> None:
        anthropic_key = LLMProviderKey.objects.create(
            team=self.team,
            provider="anthropic",
            name="anthropic key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-ant-test"},
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_on_sample/",
            {
                "evaluation_type": "llm_judge",
                "evaluation_config": {"prompt": "Is the answer correct?"},
                "model_configuration": {
                    "provider": "openai",
                    "model": "gpt-5-mini",
                    "provider_key_id": str(anthropic_key.id),
                },
                "sample_ids": [self.units["a"]["generation"]],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        mock_judge.assert_not_called()


class TestEnableBlockingWhenKeyRequired(APIBaseTest):
    """Enabling a keyless llm_judge eval must mirror the runtime provider-key gate: a config with
    no pinned key falls back to the team's active key for the same provider, else the eval needs a
    provider key of its own. Anything the serializer lets through here would just flap back to
    disabled on the next Temporal run."""

    def _create_keyless_eval(self, model_configuration=...):
        if model_configuration is ...:
            model_configuration = LLMModelConfiguration.objects.create(
                team=self.team, provider="openai", model="gpt-5-mini"
            )
        return Evaluation.objects.create(
            team=self.team,
            name="Keyless Eval",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "test"},
            output_type="boolean",
            model_configuration=model_configuration,
            enabled=False,
        )

    def _create_active_key(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Active Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        return key

    def _enable(self, eval_obj):
        return self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )

    @parameterized.expand(
        [
            ("explicit_config_no_key", True, False, "doesn't have a working one yet"),
            ("null_config_no_key", False, False, "doesn't have a working one yet"),
            ("explicit_config_unused_key", True, True, "isn't set to use it"),
            ("null_config_unused_key", False, True, "isn't set to use it"),
        ]
    )
    def test_blocks_enabling_keyless_eval_without_key(self, _name, explicit_config, has_unused_key, expected):
        if has_unused_key:
            self._create_active_key()
        eval_obj = (
            self._create_keyless_eval() if explicit_config else self._create_keyless_eval(model_configuration=None)
        )

        response = self._enable(eval_obj)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected, str(response.data))
        eval_obj.refresh_from_db()
        self.assertFalse(eval_obj.enabled)

    def test_active_team_key_enables_explicit_keyless_eval(self):
        # An explicit config with no pinned key falls back to the team's active key for the same
        # provider (mirrors runtime resolution).
        key = self._create_active_key()
        EvaluationConfig.objects.create(team=self.team, active_provider_key=key)
        eval_obj = self._create_keyless_eval()

        response = self._enable(eval_obj)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)

    def test_active_team_key_enables_null_config_eval(self):
        # Null configs resolve via the active key at runtime — the gate must not over-block them.
        key = self._create_active_key()
        EvaluationConfig.objects.create(team=self.team, active_provider_key=key)
        eval_obj = self._create_keyless_eval(model_configuration=None)

        response = self._enable(eval_obj)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)

    def test_unhealthy_active_key_blocks_null_config_eval(self):
        key = self._create_active_key()
        key.state = LLMProviderKey.State.INVALID
        key.save()
        EvaluationConfig.objects.create(team=self.team, active_provider_key=key)
        eval_obj = self._create_keyless_eval(model_configuration=None)

        response = self._enable(eval_obj)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("working provider API key", str(response.data))
        eval_obj.refresh_from_db()
        self.assertFalse(eval_obj.enabled)

    def test_blocks_creating_enabled_keyless_eval_without_key(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/",
            {
                "name": "Doomed Eval",
                "enabled": True,
                "evaluation_type": "llm_judge",
                "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                "evaluation_config": {"prompt": "test"},
                "output_type": "boolean",
                "output_config": {},
                "conditions": [{"id": "cond-1", "rollout_percentage": 100, "properties": []}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("doesn't have a working one yet", str(response.data))
        self.assertEqual(Evaluation.objects.filter(name="Doomed Eval").count(), 0)

    def test_allows_enabling_hog_eval_without_key(self):
        eval_obj = Evaluation.objects.create(
            team=self.team,
            name="Hog Eval",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            output_config={},
            enabled=False,
            created_by=self.user,
            conditions=[{"id": "cond-1", "rollout_percentage": 100, "properties": []}],
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)

    def test_allows_enabling_byok_eval(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        mc = LLMModelConfiguration.objects.create(
            team=self.team,
            provider="openai",
            model="gpt-5-mini",
            provider_key=key,
        )
        eval_obj = Evaluation.objects.create(
            team=self.team,
            name="BYOK Eval",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "test"},
            output_type="boolean",
            model_configuration=mc,
            enabled=False,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)

    def test_rejects_enabling_llm_judge_eval_with_unusable_byok_key(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.INVALID,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        mc = LLMModelConfiguration.objects.create(
            team=self.team,
            provider="openai",
            model="gpt-5-mini",
            provider_key=key,
        )
        eval_obj = Evaluation.objects.create(
            team=self.team,
            name="Invalid BYOK Eval",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "test"},
            output_type="boolean",
            model_configuration=mc,
            enabled=False,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("working provider API key", str(response.data))
        eval_obj.refresh_from_db()
        self.assertFalse(eval_obj.enabled)


class TestReEnableValidatesRootCauseResolved(APIBaseTest):
    """When an eval is in the error state, flipping enabled=True must fail unless the condition
    that put it there is resolved — otherwise the next workflow run just re-disables it for the
    same reason. Matters for agent callers who can't see a red banner."""

    def _create_errored_eval(self, status_reason, model="gpt-5-mini", provider_key=None, provider="openai"):
        mc = LLMModelConfiguration.objects.create(
            team=self.team, provider=provider, model=model, provider_key=provider_key
        )
        eval_obj = Evaluation.objects.create(
            team=self.team,
            name="Errored",
            evaluation_type="llm_judge",
            evaluation_config={"prompt": "?"},
            output_type="boolean",
            model_configuration=mc,
        )
        eval_obj.set_status("error", status_reason)
        eval_obj.refresh_from_db()
        return eval_obj

    def test_rejects_re_enable_when_provider_key_required_and_no_key(self):
        eval_obj = self._create_errored_eval(status_reason="provider_key_required")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("provider API key", str(response.data))
        eval_obj.refresh_from_db()
        self.assertFalse(eval_obj.enabled)

    def test_allows_re_enable_when_provider_key_required_and_byok_key_attached(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(status_reason="provider_key_required", provider_key=key)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)
        self.assertIsNone(eval_obj.status_reason)

    @parameterized.expand(
        [
            ("provider_key_deleted",),
            ("provider_key_invalid",),
            ("provider_key_permission_denied",),
            ("provider_key_quota_exceeded",),
            ("provider_key_rate_limited",),
        ]
    )
    def test_rejects_re_enable_when_provider_key_still_missing(self, status_reason):
        eval_obj = self._create_errored_eval(status_reason=status_reason)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("provider API key", str(response.data))

    @parameterized.expand(
        [
            ("provider_key_invalid", LLMProviderKey.State.INVALID),
            ("provider_key_permission_denied", LLMProviderKey.State.ERROR),
            ("provider_key_quota_exceeded", LLMProviderKey.State.ERROR),
            ("provider_key_rate_limited", LLMProviderKey.State.ERROR),
        ]
    )
    def test_rejects_re_enable_when_provider_key_is_still_not_usable(self, status_reason, key_state):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=key_state,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(status_reason=status_reason, provider_key=key)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("working provider API key", str(response.data))

    def test_allows_re_enable_when_model_not_found_with_existing_model_config(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(status_reason="model_not_found", provider_key=key)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)
        self.assertIsNone(eval_obj.status_reason)

    def test_re_enable_openrouter_decision_model(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openrouter",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-or-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(
            status_reason="model_not_supported", model="typesafe/jev-1.13", provider_key=key, provider="openrouter"
        )

        with (
            patch(
                "products.ai_observability.backend.llm.providers.openrouter._model_output_modalities",
                return_value={"typesafe/jev-1.13": ["decisions"]},
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
                {"enabled": True},
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.json())
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)

    def test_allows_re_enable_when_model_not_found_with_new_model(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(status_reason="model_not_found", model="missing-model")

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {
                "enabled": True,
                "model_configuration": {
                    "provider": "openai",
                    "model": "gpt-5-mini",
                    "provider_key_id": str(key.id),
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)
        self.assertIsNone(eval_obj.status_reason)

    def test_allows_re_enable_when_provider_key_attached(self):
        key = LLMProviderKey.objects.create(
            team=self.team,
            provider="openai",
            name="Key",
            state=LLMProviderKey.State.OK,
            encrypted_config={"api_key": "sk-test"},
            created_by=self.user,
        )
        eval_obj = self._create_errored_eval(status_reason="provider_key_deleted", provider_key=key)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{eval_obj.id}/",
            {"enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eval_obj.refresh_from_db()
        self.assertTrue(eval_obj.enabled)
        self.assertIsNone(eval_obj.status_reason)


class _EvaluationAccessControlCase(APIBaseTest):
    # Evaluations have their own access control resource (see ACCESS_CONTROL_RESOURCES in
    # products/access_control/backend/facade/user_access_control.py). They used to inherit from `llm_analytics`.
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.no_access_user = User.objects.create_and_join(self.organization, "eval-noaccess@posthog.com", "testtest")
        self._grant(self.no_access_user, "none")

    def _grant(
        self, user: User, access_level: str, resource: str = "evaluation", resource_id: str | None = None
    ) -> AccessControl:
        membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        return AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=membership,
        )

    def _create_evaluation(self, name: str = "Existing Evaluation", enabled: bool = False) -> Evaluation:
        return Evaluation.objects.create(
            team=self.team,
            name=name,
            enabled=enabled,
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
            created_by=self.user,
        )


class TestEvaluationsAccessControl(_EvaluationAccessControlCase):
    def setUp(self) -> None:
        super().setUp()
        self.viewer_user = User.objects.create_and_join(self.organization, "eval-viewer@posthog.com", "testtest")
        self.editor_user = User.objects.create_and_join(self.organization, "eval-editor@posthog.com", "testtest")

        self._grant(self.viewer_user, "viewer")
        self._grant(self.editor_user, "editor")

    def _create_payload(self, name: str = "New Evaluation") -> dict:
        return {
            "name": name,
            "evaluation_type": "hog",
            "evaluation_config": {"source": "return true"},
            "output_type": "boolean",
        }

    def test_no_access_user_cannot_list_or_create_evaluations(self):
        self.client.force_login(self.no_access_user)

        list_response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        assert list_response.status_code == status.HTTP_403_FORBIDDEN

        create_response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/", self._create_payload(), format="json"
        )
        assert create_response.status_code == status.HTTP_403_FORBIDDEN
        assert Evaluation.objects.count() == 0

    def test_viewer_user_can_read_but_not_write_evaluations(self):
        evaluation = self._create_evaluation()
        self.client.force_login(self.viewer_user)

        list_response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")
        assert list_response.status_code == status.HTTP_200_OK
        assert len(list_response.json()["results"]) == 1

        retrieve_response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/")
        assert retrieve_response.status_code == status.HTTP_200_OK

        create_response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/", self._create_payload(), format="json"
        )
        assert create_response.status_code == status.HTTP_403_FORBIDDEN
        assert Evaluation.objects.count() == 1

        edit_response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/",
            {"name": "Renamed by viewer"},
            format="json",
        )
        assert edit_response.status_code == status.HTTP_403_FORBIDDEN
        evaluation.refresh_from_db()
        assert evaluation.name == "Existing Evaluation"

        judge_test_response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/test_on_sample/",
            {"evaluation_type": "llm_judge"},
            format="json",
        )
        assert judge_test_response.status_code == status.HTTP_403_FORBIDDEN

    def test_editor_user_can_create_and_edit_evaluations(self):
        self.client.force_login(self.editor_user)

        create_response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/", self._create_payload(), format="json"
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        evaluation_id = create_response.json()["id"]

        edit_response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation_id}/",
            {"name": "Renamed by editor"},
            format="json",
        )
        assert edit_response.status_code == status.HTTP_200_OK
        assert edit_response.json()["name"] == "Renamed by editor"

    def test_viewer_cannot_soft_delete_evaluation(self):
        # DELETE is 405 (ForbidDestroyModel), so deletion goes through a `deleted` patch.
        evaluation = self._create_evaluation()
        self.client.force_login(self.viewer_user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/", {"deleted": True}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        evaluation.refresh_from_db()
        assert evaluation.deleted is False

    def test_retrieve_exposes_user_access_level(self):
        evaluation = self._create_evaluation()
        self.client.force_login(self.viewer_user)

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/{evaluation.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["user_access_level"] == "viewer"

    def test_object_level_grant_scopes_list_to_that_evaluation(self):
        visible = self._create_evaluation("Visible")
        self._create_evaluation("Hidden")
        self._grant(self.no_access_user, "viewer", resource_id=str(visible.id))
        self.client.force_login(self.no_access_user)

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert [result["name"] for result in results] == ["Visible"]

    @parameterized.expand(
        [
            ("test_hog", {"source": "return true"}),
            ("sample_traffic", {}),
            (
                "test_on_sample",
                {
                    "evaluation_type": "llm_judge",
                    "evaluation_config": {"prompt": "Is it correct?"},
                    "model_configuration": _DEFAULT_MODEL_CONFIGURATION,
                },
            ),
        ]
    )
    @patch("products.ai_observability.backend.logic.evaluations.preview_queries.query_ai_events")
    def test_object_level_grant_does_not_authorize_team_wide_preview(
        self, endpoint: str, payload: dict, mock_query: Mock
    ) -> None:
        visible = self._create_evaluation("Visible")
        self._grant(self.no_access_user, "viewer", resource_id=str(visible.id))
        self.client.force_login(self.no_access_user)

        response = self.client.post(f"/api/environments/{self.team.id}/evaluations/{endpoint}/", payload, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_query.assert_not_called()

    @parameterized.expand(
        [
            ("sample_traffic", "evaluation:read", status.HTTP_200_OK),
            ("test_on_sample", "evaluation:read", status.HTTP_403_FORBIDDEN),
            # Past the scope check the body is validated, so a payload without a config is a 400, not a 403.
            ("test_on_sample", "evaluation:write", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_preview_scopes_for_api_keys(self, endpoint: str, scope: str, expected_status: int) -> None:
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="preview", user=self.user, secure_value=hash_key_value(raw_key), scopes=[scope]
        )
        payload = {"evaluation_type": "sentiment"} if endpoint == "test_on_sample" else {}
        self.client.logout()

        response = self.client.post(
            f"/api/environments/{self.team.id}/evaluations/{endpoint}/",
            payload,
            format="json",
            headers={"authorization": f"Bearer {raw_key}"},
        )

        assert response.status_code == expected_status, response.json()

    def test_llm_analytics_grant_no_longer_implies_evaluation_access(self):
        # Regression guard for removing "evaluation" from RESOURCE_INHERITANCE_MAP.
        self._grant(self.no_access_user, "editor", resource="llm_analytics")
        self.client.force_login(self.no_access_user)

        response = self.client.get(f"/api/environments/{self.team.id}/evaluations/")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_model_picker_stays_on_llm_analytics_resource(self):
        # LLMModelsViewSet is shared with the playground picker, so it must not
        # require evaluation access.
        self._grant(self.no_access_user, "viewer", resource="llm_analytics")
        self.client.force_login(self.no_access_user)

        response = self.client.get(f"/api/projects/{self.team.id}/llm_analytics/models/?provider=openai")

        assert response.status_code == status.HTTP_200_OK


class TestEvaluationsOverviewAccessControl(ClickhouseTestMixin, _EvaluationAccessControlCase):
    def test_overview_hides_evaluations_the_user_cannot_see(self) -> None:
        visible = self._create_evaluation("Visible", enabled=True)
        hidden = self._create_evaluation("Hidden", enabled=True)
        self._grant(self.no_access_user, "viewer", resource_id=str(visible.id))
        for evaluation in (visible, hidden, hidden):
            _create_event(
                team=self.team,
                event="$ai_evaluation",
                distinct_id="user-1",
                timestamp="2026-03-09T10:00:00Z",
                properties={"$ai_evaluation_id": str(evaluation.id), "$ai_evaluation_result": True},
            )
        flush_persons_and_events()
        url = (
            f"/api/projects/{self.team.id}/evaluations/overview/?date_from=2026-03-08&date_to=2026-03-10"
            f"&evaluation_ids={visible.id},{hidden.id}"
        )
        # A user who sees both evaluations fills the cache first, so a shared entry would leak their totals.
        assert self.client.get(url).json()["totals"]["graded"] == 3
        self.client.force_login(self.no_access_user)

        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert [row["name"] for row in response.json()["evaluations"]] == ["Visible"]
        assert response.json()["totals"]["graded"] == 1

    @parameterized.expand([("runs",), ("score_distribution",)])
    def test_evaluation_reads_need_access_to_the_evaluation(self, endpoint: str) -> None:
        hidden = self._create_evaluation("Hidden")
        self.client.force_login(self.no_access_user)

        response = self.client.get(f"/api/projects/{self.team.id}/evaluations/{hidden.id}/{endpoint}/")

        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("period", "{id}/runs/?date_from=2026-03-10&date_to=2026-03-09", "date_from", "Must be before date_to."),
            (
                "period out of range",
                "overview/?date_to=9999-12-31",
                None,
                "The period is outside the supported date range.",
            ),
            (
                "malformed date",
                "overview/?date_from=2026-13-01",
                "date_from",
                "Enter a date (YYYY-MM-DD), an ISO 8601 datetime or a relative date such as -7d.",
            ),
            (
                "relative date past the supported range",
                "overview/?date_from=2026-03-01&date_to=-999999y",
                "date_to",
                "The period is outside the supported date range.",
            ),
            *(
                (
                    name,
                    f"overview/?date_from={quote(date_from)}",
                    "date_from",
                    "Enter a date (YYYY-MM-DD), an ISO 8601 datetime or a relative date such as -7d.",
                )
                for name, date_from in [
                    ("relative date with a non-ASCII digit", "-\u0661d"),
                    ("relative date too long to parse", "-" + "1" * 8000 + "\u0661d"),
                    ("relative date with too many digits", "-20000000h"),
                ]
            ),
            (
                "outcome without a passing rule",
                "{id}/runs/?outcome=failed",
                "outcome",
                "This evaluation has no passing rule, so its runs are neither passed nor failed.",
            ),
            (
                "score distribution without bounds",
                "{id}/score_distribution/",
                None,
                "Only a numeric evaluation with a minimum and a maximum score has a score distribution.",
            ),
        ]
    )
    def test_invalid_reads_return_400(self, _name: str, path: str, attr: str | None, detail: str) -> None:
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Score",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="numeric",
            output_config={},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/evaluations/{path.format(id=evaluation.id)}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["detail"]) == (attr, detail)

    @parameterized.expand([("all time", "all"), ("180 days", "-180d"), ("days before year one", "-999999d")])
    def test_a_period_too_long_returns_400_with_its_code(self, _name: str, date_from: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/evaluations/overview/?date_from={date_from}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["code"]) == ("date_from", "period_too_long")

    def test_a_relative_range_reads_the_overview(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/evaluations/overview/?date_from=-24h")

        assert response.status_code == status.HTTP_200_OK
