"""Typed client for the one ElevenLabs endpoint PostHog calls: text to speech with character timing.

``POST /v1/text-to-speech/{voice_id}/with-timestamps`` returns the audio and the time at which each
character is spoken in one JSON body, so a caller gets the clip's exact duration without decoding
the audio.
"""

import base64
import binascii
from collections.abc import Mapping, Sequence
from typing import cast
from urllib.parse import quote

from django.conf import settings

from posthog.dataclasses import frozen
from posthog.egress.elevenlabs.transport import elevenlabs_request
from posthog.egress.limiter.policies import Priority

ELEVENLABS_API_BASE = "https://api.elevenlabs.io"
MP3_OUTPUT_FORMAT = "mp3_44100_128"

# ElevenLabs generates the whole clip before it answers, so the read timeout is generous while the
# connect timeout stays short.
DEFAULT_SPEECH_TIMEOUT: tuple[float, float] = (5.0, 60.0)


class ElevenLabsNotConfigured(Exception):
    """No ElevenLabs API key is configured on this instance, so no call was made. Self-hosted
    deployments run without one, so callers must treat this as a normal degraded path."""


class ElevenLabsSpeechFailed(Exception):
    """ElevenLabs was reached but did not return a usable clip (HTTP error, or a body that does not
    match the documented shape). ``status_code`` is ElevenLabs' own HTTP status when it answered
    with an error."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@frozen
class SpeechClip:
    audio: bytes
    duration_seconds: float


def _as_mapping(value: object) -> Mapping[str, object] | None:
    # An isinstance check cannot narrow the key type, but these mappings come from a parsed JSON
    # body, where every key is a string by construction.
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None


def _last_end_time(alignment: Mapping[str, object] | None) -> float | None:
    end_times = alignment.get("character_end_times_seconds") if alignment is not None else None
    if not isinstance(end_times, Sequence) or isinstance(end_times, str | bytes) or not end_times:
        return None
    last = end_times[-1]
    if isinstance(last, bool) or not isinstance(last, int | float) or last <= 0:
        return None
    return float(last)


def synthesize_with_timestamps(
    text: str,
    *,
    voice_id: str,
    model_id: str,
    source: str,
    voice_settings: Mapping[str, float | bool] | None = None,
    priority: Priority = Priority.BATCH,
    timeout: float | tuple[float, float] = DEFAULT_SPEECH_TIMEOUT,
) -> SpeechClip:
    """Speak ``text`` in one voice and return the MP3 with its duration.

    Raises :class:`ElevenLabsNotConfigured` when the instance has no API key,
    :class:`ElevenLabsSpeechFailed` when ElevenLabs answers with anything but a usable clip, and
    :class:`~posthog.egress.elevenlabs.transport.ElevenLabsEgressBudgetExhausted` when our own egress
    budget sheds the call.
    """
    api_key = settings.ELEVENLABS_API_KEY
    if not api_key:
        raise ElevenLabsNotConfigured("No ELEVENLABS_API_KEY configured")

    response = elevenlabs_request(
        "POST",
        f"{ELEVENLABS_API_BASE}/v1/text-to-speech/{quote(voice_id, safe='')}/with-timestamps",
        api_key=api_key,
        source=source,
        priority=priority,
        timeout=timeout,
        params={"output_format": MP3_OUTPUT_FORMAT},
        json={
            "text": text,
            "model_id": model_id,
            **({"voice_settings": dict(voice_settings)} if voice_settings else {}),
        },
    )
    if not response.ok:
        raise ElevenLabsSpeechFailed(
            f"ElevenLabs speech returned HTTP {response.status_code}", status_code=response.status_code
        )
    try:
        body = _as_mapping(response.json())
    except ValueError as exc:
        raise ElevenLabsSpeechFailed("ElevenLabs speech returned a non-JSON body") from exc
    if body is None:
        raise ElevenLabsSpeechFailed("ElevenLabs speech returned an unexpected body")

    encoded = body.get("audio_base64")
    duration = _last_end_time(_as_mapping(body.get("alignment")))
    if not isinstance(encoded, str) or not encoded or duration is None:
        raise ElevenLabsSpeechFailed("ElevenLabs speech returned no audio or no timing")
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ElevenLabsSpeechFailed("ElevenLabs speech returned audio that is not base64") from exc
    return SpeechClip(audio=audio, duration_seconds=duration)
