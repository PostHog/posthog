"""Records the Wrapped narration, one clip per line.

The clips are made here, before the Wrapped is ready, because the player builds its timeline from each line's
duration and a person can seek to any scene. A voice that is there for some lines and missing for others is worse
than no voice, so the script gets every clip or none.
"""

from django.conf import settings

import structlog

from posthog.egress.elevenlabs.client import (
    ElevenLabsNotConfigured,
    ElevenLabsSpeechFailed,
    SpeechClip,
    synthesize_with_timestamps,
)
from posthog.egress.elevenlabs.transport import ElevenLabsEgressBudgetExhausted
from posthog.egress.limiter.policies import Priority
from posthog.storage import object_storage

from ...facade.enums import WrappedStatus
from ...models import TodayWrapped
from .script import Script, script_lines

logger = structlog.get_logger(__name__)

EGRESS_SOURCE = "today_wrapped"
# How the voice is tuned for narration: steady enough to sound the same from line to line, at its natural pace.
VOICE_SETTINGS = {"stability": 0.5, "similarity_boost": 0.75, "style": 0.0, "use_speaker_boost": True, "speed": 1.0}
# The player holds each line a little longer than the voice, so two lines do not run together.
PAUSE_AFTER_CLIP_MS = 350


def audio_key(team_id: int, wrapped_id: str, line: str) -> str:
    return f"{settings.OBJECT_STORAGE_TODAY_WRAPPED_FOLDER}/{team_id}/{wrapped_id}/{line}.mp3"


def voice_narration(team_id: int, wrapped_id: str) -> None:
    if not (settings.ELEVENLABS_API_KEY and settings.TODAY_WRAPPED_VOICE_ID):
        return
    rows = TodayWrapped.objects.for_team(team_id).filter(id=wrapped_id, status=WrappedStatus.COMPUTING)
    row = rows.first()
    if row is None or not row.script:
        return
    script: Script = row.script
    clips = record_clips(team_id, script)
    if clips is None:
        return
    written: list[str] = []
    try:
        for key, clip in clips.items():
            object_storage.write(audio_key(team_id, wrapped_id, key), clip.audio, extras={"ContentType": "audio/mpeg"})
            written.append(audio_key(team_id, wrapped_id, key))
    except Exception:
        logger.warning("today_wrapped_voiceover_not_stored", team_id=team_id, exc_info=True)
        object_storage.delete_objects(written)
        return
    lines = script_lines(script)
    for key, clip in clips.items():
        lines[key]["audio"] = key
        lines[key]["durationMs"] = round(clip.duration_seconds * 1000) + PAUSE_AFTER_CLIP_MS
    rows.update(script=script)


def record_clips(team_id: int, script: Script) -> dict[str, SpeechClip] | None:
    """A clip for every line of the script, or None when any line could not be recorded."""
    clips: dict[str, SpeechClip] = {}
    try:
        for key, line in script_lines(script).items():
            clips[key] = synthesize_with_timestamps(
                line["text"].replace("\n", " "),
                voice_id=settings.TODAY_WRAPPED_VOICE_ID,
                model_id=settings.TODAY_WRAPPED_VOICE_MODEL,
                voice_settings=VOICE_SETTINGS,
                source=EGRESS_SOURCE,
                priority=Priority.BATCH,
            )
    except (ElevenLabsEgressBudgetExhausted, ElevenLabsSpeechFailed, ElevenLabsNotConfigured) as error:
        logger.warning("today_wrapped_voiceover_skipped", team_id=team_id, reason=type(error).__name__)
        return None
    except Exception:
        # A network error must cost the voice and not the Wrapped.
        logger.warning("today_wrapped_voiceover_skipped", team_id=team_id, reason="request_failed", exc_info=True)
        return None
    return clips
