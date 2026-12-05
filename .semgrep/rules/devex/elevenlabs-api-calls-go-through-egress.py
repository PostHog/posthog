# ruff: noqa: F841
import httpx
import requests

from posthog.egress.elevenlabs.client import synthesize_with_timestamps

# ruleid: elevenlabs-api-calls-go-through-egress-wide
ELEVENLABS_API_URL = "https://api.elevenlabs.io"


def flagged_literal_url(api_key: str):
    # ruleid: elevenlabs-api-calls-go-through-egress
    return requests.get("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": api_key})


def flagged_fstring_url(voice_id: str):
    # ruleid: elevenlabs-api-calls-go-through-egress
    return requests.request("POST", f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}")


def flagged_keyword_url(api_key: str):
    # ruleid: elevenlabs-api-calls-go-through-egress
    return requests.post(url="https://api.elevenlabs.io/v1/sound-generation", headers={"xi-api-key": api_key})


def ok_through_client():
    # ok: elevenlabs-api-calls-go-through-egress
    return synthesize_with_timestamps("Hello.", voice_id="voice", model_id="eleven_multilingual_v2", source="test")


def ok_other_host():
    # ok: elevenlabs-api-calls-go-through-egress
    return requests.get("https://elevenlabs.io/docs")


def flagged_session(voice_id: str):
    session = requests.Session()
    # ruleid: elevenlabs-api-calls-go-through-egress-wide
    return session.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}")


def flagged_httpx():
    # ruleid: elevenlabs-api-calls-go-through-egress-wide
    return httpx.post("https://api.elevenlabs.io/v1/text-to-speech/voice")


def ok_wide_other_host():
    # ok: elevenlabs-api-calls-go-through-egress-wide
    return httpx.get("https://elevenlabs.io/docs")


def reported_at_the_constant(path: str):
    # ok: elevenlabs-api-calls-go-through-egress-wide
    return requests.post(ELEVENLABS_API_URL + path)
