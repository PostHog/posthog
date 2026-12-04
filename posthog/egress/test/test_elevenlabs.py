import json
import base64
from collections.abc import Mapping
from typing import Any

from django.test import SimpleTestCase, override_settings

import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.elevenlabs.client import (
    ELEVENLABS_API_BASE,
    ElevenLabsNotConfigured,
    ElevenLabsSpeechFailed,
    synthesize_with_timestamps,
)
from posthog.egress.elevenlabs.limiter import elevenlabs_account_key
from posthog.egress.elevenlabs.transport import ElevenLabsEgressBudgetExhausted
from posthog.egress.limiter.policies import resolve_policy
from posthog.redis import get_client

_FAKE_API_KEY = "fake-key-for-tests"
_AUDIO = b"ID3 fake mp3 bytes"
_CLIP = {
    "audio_base64": base64.b64encode(_AUDIO).decode(),
    "alignment": {
        "characters": ["H", "i"],
        "character_start_times_seconds": [0.0, 0.2],
        "character_end_times_seconds": [0.2, 0.45],
    },
}


def _speech_url(voice_id: str) -> str:
    return f"{ELEVENLABS_API_BASE}/v1/text-to-speech/{voice_id}/with-timestamps"


def _request_count(status_code: str) -> float:
    labels = {
        "domain": "elevenlabs",
        "scope": "default",
        "method": "POST",
        "endpoint": "/v1/text-to-speech/{voice_id}/with-timestamps",
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


def _label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "elevenlabs"
        for value in sample.labels.values()
    ]


def _speak(voice_id: str = "voiceA1") -> Any:
    return synthesize_with_timestamps(
        "Hi", voice_id=voice_id, model_id="eleven_multilingual_v2", source="test", voice_settings={"stability": 0.5}
    )


def _reset_budget() -> None:
    for key in get_client().scan_iter(f"*{elevenlabs_account_key()}*"):
        get_client().delete(key)


@override_settings(ELEVENLABS_API_KEY=_FAKE_API_KEY)
class TestElevenLabsEgress(SimpleTestCase):
    def setUp(self) -> None:
        _reset_budget()

    def test_speech_sends_the_documented_request_and_records_one_endpoint_for_every_voice(self) -> None:
        before = _request_count("200")
        with responses.RequestsMock() as elevenlabs:
            elevenlabs.add(responses.POST, _speech_url("voiceA1"), json=_CLIP)
            elevenlabs.add(responses.POST, _speech_url("voiceB2"), json=_CLIP)

            clip = _speak("voiceA1")
            _speak("voiceB2")

            sent = elevenlabs.calls[0].request
        assert (clip.audio, clip.duration_seconds) == (_AUDIO, 0.45)
        assert sent.headers["xi-api-key"] == _FAKE_API_KEY
        assert sent.url == f"{_speech_url('voiceA1')}?output_format=mp3_44100_128"
        assert json.loads(sent.body) == {
            "text": "Hi",
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.5},
        }
        assert _request_count("200") == before + 2
        assert not any(value in ("voiceA1", "voiceB2") or _FAKE_API_KEY in value for value in _label_values())

    @parameterized.expand(
        [
            ("http_error", 401, {"detail": {"status": "invalid_api_key"}}),
            ("no_audio", 200, {"alignment": _CLIP["alignment"]}),
            ("audio_not_base64", 200, {**_CLIP, "audio_base64": "not base64!"}),
            ("no_alignment", 200, {"audio_base64": _CLIP["audio_base64"], "alignment": None}),
            ("no_end_times", 200, {**_CLIP, "alignment": {"character_end_times_seconds": []}}),
            ("body_is_a_list", 200, []),
        ]
    )
    def test_speech_raises_rather_than_returning_a_clip_without_audio_or_timing(
        self, _name: str, status: int, body: Mapping[str, Any] | list[Any]
    ) -> None:
        with responses.RequestsMock() as elevenlabs, self.assertRaises(ElevenLabsSpeechFailed):
            elevenlabs.add(responses.POST, _speech_url("voiceA1"), status=status, json=body)
            _speak()

    @override_settings(ELEVENLABS_API_KEY="")
    def test_speech_without_a_configured_key_never_calls_out(self) -> None:
        with responses.RequestsMock() as elevenlabs, self.assertRaises(ElevenLabsNotConfigured):
            _speak()
        assert len(elevenlabs.calls) == 0

    @override_settings(ELEVENLABS_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_spent_budget_sheds_the_next_call_before_it_is_sent(self) -> None:
        with responses.RequestsMock() as elevenlabs:
            elevenlabs.add(responses.POST, _speech_url("voiceA1"), json=_CLIP)

            _speak()
            with self.assertRaises(ElevenLabsEgressBudgetExhausted):
                _speak()

            assert len(elevenlabs.calls) == 1

    @override_settings(ELEVENLABS_EGRESS_PER_MINUTE_BUDGET=7, ELEVENLABS_EGRESS_HOURLY_BUDGET=11)
    def test_budgets_come_from_the_settings_they_are_named_after(self) -> None:
        assert resolve_policy(elevenlabs_account_key()).limits == ((7, 60.0), (11, 3600.0))
