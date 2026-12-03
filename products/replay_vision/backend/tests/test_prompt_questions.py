import json
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from products.replay_vision.backend.built_in_scans import BUILT_IN_SCANS, BuiltInScanKey
from products.replay_vision.backend.inline_scan import create_inline_scanner
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    ScannerModel,
    ScannerType,
    prompt_fingerprint,
)
from products.replay_vision.backend.prompt_questions import (
    MAX_MODEL_CALLS_PER_TEAM_PER_HOUR,
    MAX_QUESTION_CHARS,
    _budget_key,
    condense_prompt,
    question_for_snapshot,
    scanner_question,
)
from products.replay_vision.backend.tests.helpers import snapshot_for

SUMMARY = BUILT_IN_SCANS[BuiltInScanKey.SUMMARIZE_RECORDING]
PROMPT = "Did the user struggle to complete checkout?\n\nAnswer yes if they retried the payment form."
LONG_FIRST_LINE = "Look at " + "the checkout flow and " * 20


def _model_says(client: MagicMock, question: str, valence: str = "bad") -> None:
    client.return_value.generate_content.side_effect = None
    client.return_value.generate_content.return_value = MagicMock(
        text=json.dumps({"question": question, "valence": valence})
    )


class TestPromptQuestions(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        estimate = patch("products.replay_vision.backend.api.scanners.lifecycle.refresh_scanner_estimate")
        estimate.start()
        self.addCleanup(estimate.stop)
        client = patch("products.replay_vision.backend.prompt_questions.gemini_text_models")
        self.client_mock = client.start()
        self.addCleanup(client.stop)
        _model_says(self.client_mock, "Did the user struggle at checkout?")

    @property
    def scanners_url(self) -> str:
        return f"/api/projects/{self.team.id}/vision/scanners/"

    def _scanner(self, **overrides: Any) -> ReplayScanner:
        fields: dict[str, Any] = {
            "team": self.team,
            "name": "checkout",
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": PROMPT},
            "model": ScannerModel.GEMINI_3_8_FLASH,
            **overrides,
        }
        return ReplayScanner.objects.create(**fields)

    @parameterized.expand(
        [
            (
                "model_answer",
                "Did the user struggle at checkout?",
                PROMPT,
                True,
                "Did the user struggle at checkout?",
                "bad",
            ),
            (
                "not_a_question_keeps_valence",
                "Checkout struggles",
                PROMPT,
                True,
                "Did the user struggle to complete checkout?",
                "bad",
            ),
            (
                "too_long",
                "Did " + "x" * MAX_QUESTION_CHARS + "?",
                PROMPT,
                True,
                "Did the user struggle to complete checkout?",
                "bad",
            ),
            ("model_error", None, PROMPT, True, "Did the user struggle to complete checkout?", ""),
            ("client_setup_fails", "setup-fails", PROMPT, True, "Did the user struggle to complete checkout?", ""),
            (
                "no_ai_consent",
                "Did the user struggle at checkout?",
                PROMPT,
                False,
                "Did the user struggle to complete checkout?",
                "",
            ),
            (
                "long_first_line_is_cut",
                None,
                LONG_FIRST_LINE,
                True,
                LONG_FIRST_LINE[: MAX_QUESTION_CHARS - 1].rstrip() + "…",
                "",
            ),
            ("empty_prompt", "Did anything happen?", "   ", True, "", ""),
        ]
    )
    def test_condense_prompt(
        self,
        _name: str,
        reply: str | None,
        prompt: str,
        consent: bool,
        expected: str,
        expected_valence: str,
    ) -> None:
        if reply is None:
            self.client_mock.return_value.generate_content.side_effect = RuntimeError("provider down")
        elif reply == "setup-fails":
            self.client_mock.side_effect = ValueError("missing API key")
        else:
            _model_says(self.client_mock, reply)
        self.organization.is_ai_data_processing_approved = consent
        self.organization.save()

        question = condense_prompt(team_id=self.team.id, scanner_type="monitor", scanner_config={"prompt": prompt})

        assert question.question == expected
        assert (question.valence or "") == expected_valence
        assert question.source == prompt_fingerprint(prompt)
        if not consent:
            self.client_mock.return_value.generate_content.assert_not_called()

    def test_team_over_its_hourly_budget_falls_back_without_a_model_call(self) -> None:
        cache.set(_budget_key(self.team.id), MAX_MODEL_CALLS_PER_TEAM_PER_HOUR, timeout=3600)
        self.addCleanup(cache.delete, _budget_key(self.team.id))

        question = condense_prompt(team_id=self.team.id, scanner_type="monitor", scanner_config={"prompt": PROMPT})

        assert question.question == "Did the user struggle to complete checkout?"
        self.client_mock.return_value.generate_content.assert_not_called()

    @parameterized.expand(
        [
            ("matches_the_prompt", "Did the user struggle at checkout?", PROMPT, "Did the user struggle at checkout?"),
            (
                "written_for_another_prompt",
                "Did the user abandon their cart?",
                "Other prompt",
                "Did the user struggle to complete checkout?",
            ),
            ("none_yet", "", "", "Did the user struggle to complete checkout?"),
        ]
    )
    def test_scanner_question_only_trusts_a_question_for_the_current_prompt(
        self, _name: str, question: str, source_prompt: str, expected: str
    ) -> None:
        scanner = self._scanner()
        ReplayScanner.objects.filter(pk=scanner.pk).update(
            prompt_question=question, prompt_question_source=prompt_fingerprint(source_prompt) if source_prompt else ""
        )
        scanner.refresh_from_db()

        assert scanner_question(scanner) == expected

    def test_scanner_writes_keep_the_question_in_step_with_the_prompt(self) -> None:
        created = self.client.post(
            self.scanners_url,
            data={
                "name": "checkout",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": PROMPT},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        assert created.status_code == 201, created.json()
        scanner = ReplayScanner.objects.get(id=created.json()["id"])
        assert scanner.prompt_question == "Did the user struggle at checkout?"
        assert scanner.prompt_question_source == prompt_fingerprint(PROMPT)

        calls = self.client_mock.return_value.generate_content.call_count
        renamed = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"name": "renamed"}, format="json")
        assert renamed.status_code == 200, renamed.json()
        assert self.client_mock.return_value.generate_content.call_count == calls

        _model_says(self.client_mock, "Did the user abandon their cart?")
        edited = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_config": {"prompt": "Did the user abandon their cart?"}},
            format="json",
        )
        assert edited.status_code == 200, edited.json()
        scanner.refresh_from_db()
        assert scanner.prompt_question == "Did the user abandon their cart?"
        assert scanner.prompt_question_source == prompt_fingerprint("Did the user abandon their cart?")

    def test_scale_label_edit_judges_the_valence_again(self) -> None:
        _model_says(self.client_mock, "How frustrated did the user appear?", valence="bad")
        config: dict[str, Any] = {"prompt": PROMPT, "scale": {"min": 0, "max": 10, "label": "frustration"}}
        created = self.client.post(
            self.scanners_url,
            data={
                "name": "mood",
                "scanner_type": ScannerType.SCORER,
                "scanner_config": config,
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        assert created.status_code == 201, created.json()

        _model_says(self.client_mock, "How satisfied did the user appear?", valence="good")
        config["scale"]["label"] = "satisfaction"
        edited = self.client.patch(
            f"{self.scanners_url}{created.json()['id']}/", data={"scanner_config": config}, format="json"
        )
        assert edited.status_code == 200, edited.json()
        scanner = ReplayScanner.objects.get(id=created.json()["id"])
        assert (scanner.prompt_question, scanner.prompt_valence) == ("How satisfied did the user appear?", "good")

    def test_observation_shows_the_question_only_for_the_prompt_it_was_scanned_with(self) -> None:
        scanner = self._scanner(prompt_question="Did the user struggle at checkout?", prompt_valence="bad")
        scanner.prompt_question_source = prompt_fingerprint(PROMPT)
        scanner.save()
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            team=self.team,
            session_id="session-1",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            scanner_snapshot=snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        url = f"/api/projects/{self.team.id}/vision/observations/{observation.id}/"

        assert self.client.get(url).json()["prompt_question"] == "Did the user struggle at checkout?"
        assert self.client.get(url).json()["prompt_valence"] == "bad"

        ReplayScanner.objects.filter(pk=scanner.pk).update(
            scanner_config={"prompt": "Did the user abandon their cart?"},
            prompt_question="Did the user abandon their cart?",
            prompt_question_source=prompt_fingerprint("Did the user abandon their cart?"),
        )
        assert self.client.get(url).json()["prompt_question"] is None
        assert self.client.get(url).json()["prompt_valence"] is None

    def test_inline_scanners_only_ever_get_a_built_in_question(self) -> None:
        self.client_mock.return_value.generate_content.reset_mock()
        summarize = create_inline_scanner(
            team=self.team,
            key="summarize-button",
            scanner_type=SUMMARY.scanner_type,
            scanner_config=SUMMARY.scanner_config(),
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        custom = create_inline_scanner(
            team=self.team,
            key="one-off",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "Did the user open the pricing page?"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        assert (summarize.prompt_question, custom.prompt_question) == (SUMMARY.question, "")
        self.client_mock.return_value.generate_content.assert_not_called()


class TestPromptQuestionSourceFingerprint(SimpleTestCase):
    # Every stored question is matched against this text, so changing it for any stored shape regenerates questions.
    @parameterized.expand(
        [
            ("monitor", {"prompt": "Did checkout fail?", "allow_inconclusive": True}, "Did checkout fail?"),
            ("classifier", {"prompt": "Which step?", "tags": ["a", "b"], "multi_label": False}, "Which step?"),
            ("summarizer", {"prompt": "Summarize it", "length": "short"}, "Summarize it"),
            ("experiment", {"prompt": "Compare", "experiment_id": 7, "variants": ["control"]}, "Compare"),
            (
                "scorer_int_scale",
                {"prompt": "How frustrated?", "scale": {"min": 1, "max": 5, "label": "frustration"}},
                "How frustrated?\n\nScale: 1 to 5, measuring frustration",
            ),
            (
                "scorer_float_scale",
                {"prompt": "How fast?", "scale": {"min": 0.5, "max": 2.5}},
                "How fast?\n\nScale: 0.5 to 2.5",
            ),
            (
                "scorer_whole_float_scale",
                {"prompt": "How fast?", "scale": {"min": 1.0, "max": 10.0, "label": "speed"}},
                "How fast?\n\nScale: 1.0 to 10.0, measuring speed",
            ),
            ("scorer_missing_scale", {"prompt": "How fast?"}, "How fast?"),
            (
                "scorer_scale_with_extra_keys",
                {"prompt": "How hard?", "scale": {"min": 1, "max": 5, "label": "effort", "step": 1}},
                "How hard?\n\nScale: 1 to 5, measuring effort",
            ),
            ("scorer_scale_not_a_dict", {"prompt": "How hard?", "scale": "1-5"}, "How hard?"),
            ("scorer_scale_missing_min", {"prompt": "How hard?", "scale": {"max": 5}}, "How hard?\n\nScale: None to 5"),
            (
                "scorer_scale_text_bounds",
                {"prompt": "How hard?", "scale": {"min": "1", "max": "5", "label": 3}},
                "How hard?\n\nScale: 1 to 5, measuring 3",
            ),
            (
                "scorer_scale_empty_label",
                {"prompt": "How hard?", "scale": {"min": 1, "max": 5, "label": ""}},
                "How hard?\n\nScale: 1 to 5",
            ),
            (
                "monitor_carrying_a_scale",
                {"prompt": "Did it work?", "scale": {"min": 1, "max": 3}},
                "Did it work?\n\nScale: 1 to 3",
            ),
            ("missing_prompt", {"scale": {"min": 1, "max": 5}}, "\n\nScale: 1 to 5"),
            ("prompt_not_a_string", {"prompt": 5}, ""),
            ("config_none", None, ""),
            ("config_a_list", ["Did checkout fail?"], ""),
        ]
    )
    def test_source_fingerprints_stored_config_shapes(self, _name: str, config: Any, fingerprinted_text: str) -> None:
        assert (
            question_for_snapshot(
                snapshot_config=config, question="Kept?", source=prompt_fingerprint(fingerprinted_text)
            )
            == "Kept?"
        )
