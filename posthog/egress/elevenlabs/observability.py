"""ElevenLabs egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="elevenlabs"``.

ElevenLabs documents concurrency headers but no rate-limit status headers, so the domain has no
header parser and its gauges stay empty.
"""

from urllib.parse import urlparse

from posthog.egress.observability.observability import EgressObservability, shared_egress_metrics

_VOICE_COLLECTIONS = frozenset({"text-to-speech", "voices"})


def _normalize_elevenlabs_endpoint(url: str | None) -> str:
    """Template the voice id out of an ElevenLabs path, so the endpoint label does not mint one series
    per voice. Voice ids are alphanumeric, so the default normalizer would keep them."""
    if not url:
        return "unknown"
    path = urlparse(url).path.strip("/")
    if not path:
        return "/"
    segments = path.split("/")
    previous_segments = ["", *segments[:-1]]
    return "/" + "/".join(
        "{voice_id}" if previous in _VOICE_COLLECTIONS else segment
        for previous, segment in zip(previous_segments, segments)
    )


elevenlabs_egress = EgressObservability(
    shared_egress_metrics("elevenlabs"), endpoint_normalizer=_normalize_elevenlabs_endpoint
)
