from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from parameterized import parameterized

from products.tasks.backend.models import SandboxCustomImage
from products.tasks.backend.temporal.build_image.activities import (
    SCAN_JUDGE_AI_PRODUCT,
    SCAN_JUDGE_MODEL,
    _capture_build_finished,
    _judge_spec_safety,
    _parse_scan_verdict,
)


class TestParseScanVerdict:
    @parameterized.expand(
        [
            ("missing_findings", '{"passed":true}'),
            ("json_fence", '```json\n{"passed":true}\n```'),
            ("prose_prefix", 'Scan result:\n{"passed":true}'),
        ]
    )
    def test_accepts_valid_verdict_wrappers(self, _name: str, content: str) -> None:
        verdict = _parse_scan_verdict(content)

        assert verdict.passed is True
        assert verdict.findings == []


@override_settings(AI_GATEWAY_API_KEY="phs_worker_key")
@patch("posthog.llm.gateway_client.build_ai_gateway_openai_client")
def test_security_scan_uses_glm_json_output(mock_build_client: MagicMock) -> None:
    response = mock_build_client.return_value.chat.completions.create.return_value
    response.choices = [MagicMock()]
    response.choices[
        0
    ].message.content = '{"passed":true,"findings":[{"severity":"low","detail":"Pinned development tool"}]}'

    result = _judge_spec_safety("apt_packages:\n  - git", team_id=42, repository="posthog/posthog")

    assert result.passed is True
    assert result.findings == [{"severity": "low", "detail": "Pinned development tool"}]
    mock_build_client.assert_called_once_with(
        api_key="phs_worker_key",
        ai_product=SCAN_JUDGE_AI_PRODUCT,
        properties={"team_id": "42"},
        distinct_id="team-42",
    )
    request = mock_build_client.return_value.chat.completions.create.call_args.kwargs
    assert request["model"] == SCAN_JUDGE_MODEL == "zai-org/glm-5.2"
    assert request["response_format"] == {"type": "json_object"}


class TestCaptureBuildFinished(BaseTest):
    @parameterized.expand([("succeeded",), ("failed",)])
    @patch("posthog.event_usage.posthoganalytics.capture")
    def test_attributes_event_to_user_who_started_build(self, status: str, mock_capture: MagicMock) -> None:
        image = SandboxCustomImage(team=self.team, created_by=self.user, name="img")
        image.save()

        _capture_build_finished(image, status, self.user.id)  # type: ignore[arg-type]

        mock_capture.assert_called_once()
        kwargs = mock_capture.call_args.kwargs
        assert kwargs["distinct_id"] == str(self.user.distinct_id)
        assert kwargs["event"] == "Sandbox custom image build finished"
        assert {"status": status, "image_id": str(image.id)}.items() <= kwargs["properties"].items()
        assert kwargs["groups"]["project"] == str(self.team.uuid)

    @patch("posthog.event_usage.posthoganalytics.capture")
    def test_skips_builds_without_a_starting_user(self, mock_capture: MagicMock) -> None:
        image = SandboxCustomImage(team=self.team, created_by=self.user, name="img")
        image.save()

        _capture_build_finished(image, "succeeded", None)

        mock_capture.assert_not_called()
