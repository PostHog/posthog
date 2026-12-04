from types import SimpleNamespace
from typing import cast

import pytest
from unittest.mock import patch

from django.test import override_settings

from posthog.egress.elevenlabs.client import ElevenLabsSpeechFailed, SpeechClip
from posthog.models import Team

from products.today.backend.logic.wrapped import voiceover
from products.today.backend.logic.wrapped.narration import apply_rewrites, narrator_rewrites
from products.today.backend.logic.wrapped.script import build_script, script_lines
from products.today.backend.tests.test_wrapped_script import full_stats

TEMPLATE = "14 million pageviews, and the summit\nwas the week of September 24."


@pytest.mark.parametrize(
    "rewrite,expected",
    [
        pytest.param(
            "Fourteen million pageviews!\nThe top was the week of September 24.",
            "Fourteen million pageviews!\nThe top was the week of September 24.",
            id="a usable line replaces the template",
        ),
        pytest.param("The summit was September 24, with a view over 14 million.", TEMPLATE, id="a row is too long"),
        pytest.param("One row.\nTwo rows.\nThree rows.", TEMPLATE, id="too many rows"),
        pytest.param("15 million pageviews\nat the summit.", TEMPLATE, id="a number the template does not have"),
        pytest.param("14 million pageviews 🎉", TEMPLATE, id="an emoji"),
        pytest.param("  ", TEMPLATE, id="empty"),
        pytest.param(None, TEMPLATE, id="missing"),
        pytest.param(["14 million"], TEMPLATE, id="not text"),
    ],
)
def test_a_line_the_narrator_got_wrong_keeps_its_template_text(rewrite: object, expected: str) -> None:
    script = build_script(full_stats(1_000_000))
    intro = script["intro"]["text"]

    apply_rewrites(script, {} if rewrite is None else {"s0-n1": rewrite, "not-a-line": "Ignored."})

    lines = script_lines(script)
    assert lines["s0-n1"]["text"] == expected
    assert lines["intro"]["text"] == intro


@override_settings(AI_GATEWAY_URL="", AI_GATEWAY_API_KEY="")
def test_without_a_gateway_the_narrator_rewrites_nothing() -> None:
    team = cast(Team, SimpleNamespace(id=1, name="Hedgebox"))

    assert narrator_rewrites(team, build_script(full_stats())) == {}


@override_settings(ELEVENLABS_API_KEY="key", TODAY_WRAPPED_VOICE_ID="voice")
def test_one_line_without_a_clip_leaves_the_whole_script_without_a_voice() -> None:
    script = build_script(full_stats())
    clips = [SpeechClip(audio=b"mp3", duration_seconds=1.0), ElevenLabsSpeechFailed("HTTP 500", status_code=500)]

    with patch.object(voiceover, "synthesize_with_timestamps", side_effect=clips) as synthesize:
        assert voiceover.record_clips(1, script) is None

    assert synthesize.call_count == 2


@pytest.mark.parametrize("configured", [{"ELEVENLABS_API_KEY": "key"}, {"TODAY_WRAPPED_VOICE_ID": "voice"}])
def test_the_voiceover_is_skipped_unless_the_key_and_the_voice_are_both_set(configured: dict[str, str]) -> None:
    settings = {"ELEVENLABS_API_KEY": "", "TODAY_WRAPPED_VOICE_ID": "", **configured}

    with override_settings(**settings), patch.object(voiceover, "synthesize_with_timestamps") as synthesize:
        voiceover.voice_narration(1, "00000000-0000-0000-0000-000000000000")

    synthesize.assert_not_called()
