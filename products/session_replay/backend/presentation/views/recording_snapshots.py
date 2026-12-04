"""What the snapshots endpoint serves the player: block sources, block contents, and the tokens to read them with."""

from __future__ import annotations

import struct
from typing import Any
from urllib.parse import quote

from prometheus_client import Counter, Histogram
from rest_framework import exceptions, serializers
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.utils.encoders import JSONEncoder

from posthog.api.utils import safe_clickhouse_string
from posthog.auth import (
    ExportRendererAuthentication,
    JwtAuthentication,
    SessionAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
)
from posthog.dataclasses import frozen
from posthog.models import User
from posthog.oauth_provenance import get_oauth_access_token

from products.session_replay.backend.facade import api as session_replay_api
from products.session_replay.backend.facade.contracts import ReplayBlocksToken

SNAPSHOTS_BY_PERSONAL_API_KEY_COUNTER = Counter(
    "snapshots_personal_api_key_counter",
    "Requests for recording snapshots per personal api key",
    labelnames=["key_label", "source"],
)

SNAPSHOT_SOURCE_REQUESTED = Counter(
    "session_snapshots_requested_counter",
    "When calling the API and providing a concrete snapshot type to load.",
    labelnames=["source", "is_personal_api_key", "auth_type"],
)

GATHER_RECORDING_SOURCES_HISTOGRAM = Histogram(
    "session_snapshots_gather_recording_sources_histogram",
    "Time taken to gather recording sources",
    labelnames=["blob_version"],
)

STREAM_RESPONSE_TO_CLIENT_HISTOGRAM = Histogram(
    "session_snapshots_stream_response_to_client_histogram",
    "Time taken to stream a session snapshot to the client",
    labelnames=["blob_version", "decompress"],
)

FETCH_BLOCKS_HISTOGRAM = Histogram(
    "session_snapshots_fetch_blocks_seconds",
    "Time taken to fetch recording blocks from storage",
    labelnames=["decompress"],
)

# The replay asset proxy serves only the web player under a login session, a share link, or an export.
# Every OAuth client gets no token, which includes the player in standalone OAuth mode, and so do personal API keys.
_PLAYER_AUTHENTICATION_CLASSES = (
    SessionAuthentication,
    SharingAccessTokenAuthentication,
    SharingPasswordProtectedAuthentication,
    ExportRendererAuthentication,
)

# Every blob key in a range becomes a block that recording-api decompresses and holds in memory to serve.
SNAPSHOT_MAX_BLOB_KEYS_PLAYER = 100

SNAPSHOT_MAX_BLOB_KEYS_SCRIPTED = 20


def _max_snapshot_blob_keys(request: Request) -> int:
    authenticator = getattr(request, "successful_authenticator", None)
    if isinstance(authenticator, (*_PLAYER_AUTHENTICATION_CLASSES, JwtAuthentication)):
        return SNAPSHOT_MAX_BLOB_KEYS_PLAYER
    application = getattr(get_oauth_access_token(request), "application", None)
    # Only staff can mark an application first-party, so a client cannot opt itself into the player limit.
    if application is not None and application.is_first_party:
        return SNAPSHOT_MAX_BLOB_KEYS_PLAYER
    return SNAPSHOT_MAX_BLOB_KEYS_SCRIPTED


def _replay_proxy_token_for_player(request: Request, team_id: int) -> str | None:
    if not isinstance(getattr(request, "successful_authenticator", None), _PLAYER_AUTHENTICATION_CLASSES):
        return None
    return session_replay_api.replay_proxy_token(team_id=team_id)


def _replay_blocks_viewer(request: Request) -> str | None:
    """Who the player is watching as, for the block URLs and the per-viewer rate limit. A team's exports share one viewer,
    so an export cannot use up its creator's rate limit, and creating many exports does not add budget. None for any
    caller that is not the player, which keeps reading blocks through Django. Share links also stay on Django, because a
    block token cannot see a share being disabled or its password revoked."""
    authenticator = getattr(request, "successful_authenticator", None)
    if not isinstance(request.user, User):
        return None
    if isinstance(authenticator, ExportRendererAuthentication):
        return f"e{authenticator.team_id}"
    if isinstance(authenticator, SessionAuthentication):
        return f"u{request.user.pk}"
    return None


@frozen
class ReplayBlocksAccess:
    path_prefix: str
    token: ReplayBlocksToken


def _replay_blocks_access_for_player(request: Request, team_id: int, session_id: str) -> ReplayBlocksAccess | None:
    viewer = _replay_blocks_viewer(request)
    if viewer is None:
        return None
    token = session_replay_api.replay_blocks_token(team_id=team_id, session_id=session_id, viewer=viewer)
    if token is None:
        return None
    return ReplayBlocksAccess(
        path_prefix=f"/replay-blocks/{team_id}/{quote(session_id, safe='')}/{viewer}/", token=token
    )


class SurrogatePairSafeJSONEncoder(JSONEncoder):
    def encode(self, o: object) -> str:
        return safe_clickhouse_string(super().encode(o), with_counter=False)


class SurrogatePairSafeJSONRenderer(JSONRenderer):
    """
    Blob snapshots are compressed data which we pass through from blob storage.
    Realtime snapshot API returns "bare" JSON from Redis.
    We can be sure that the "bare" data could contain surrogate pairs
    from the browser's console logs.

    This JSON renderer ensures that the stringified JSON does not have any unescaped surrogate pairs.

    Because it has to override the encoder, it can't use orjson.
    """

    encoder_class = SurrogatePairSafeJSONEncoder


class SessionRecordingSnapshotsSourceSerializer(serializers.Serializer):
    source = serializers.CharField()  # type: ignore
    start_timestamp = serializers.DateTimeField(allow_null=True)
    end_timestamp = serializers.DateTimeField(allow_null=True)
    blob_key = serializers.CharField(allow_null=True)
    url = serializers.CharField(
        required=False,
        help_text="Same-origin path where the player fetches this block directly, sending block_token as a Bearer token. Absent when the block must be read through this endpoint.",
    )


class SessionRecordingSourcesSerializer(serializers.Serializer):
    sources = serializers.ListField(child=SessionRecordingSnapshotsSourceSerializer(), required=False)
    snapshots = serializers.ListField(required=False)
    replay_proxy_token = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Short-lived token that the player sends to the replay asset proxy with each font or script request. Null when this install has no proxy signing key.",
    )
    block_token = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Short-lived token for the source urls, scoped to this recording. Null when no source has a url.",
    )
    block_token_expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When block_token expires. List the sources again for a new one.",
    )


class SessionRecordingSnapshotsRequestSerializer(serializers.Serializer):
    # shared
    # need to ignore type here because mypy is being weird
    source = serializers.CharField(required=False, allow_null=True)  # type: ignore
    blob_key = serializers.CharField(required=False, allow_blank=True, help_text="Single blob key to fetch")
    decompress = serializers.BooleanField(
        default=True,
        help_text="Whether to decompress blocks server-side (default: True for backward compatibility)",
    )

    # v2
    start_blob_key = serializers.CharField(required=False, allow_blank=True, help_text="Start of blob key range")
    end_blob_key = serializers.CharField(required=False, allow_blank=True, help_text="End of blob key range")

    # v1
    if_none_match = serializers.SerializerMethodField()

    def get_if_none_match(self) -> str | None:
        return self.context.get("if_none_match")

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        source = data.get("source")
        start_blob_key = data.get("start_blob_key")
        end_blob_key = data.get("end_blob_key")
        if source not in ["blob_v2", None]:
            raise exceptions.ValidationError("Invalid source must be one of [blob_v2, None]")

        # Validate blob_v2 parameters
        if source == "blob_v2":
            if not start_blob_key or not end_blob_key:
                raise serializers.ValidationError("Must provide both start blob key and end blob key")

            try:
                data["min_blob_key"] = int(start_blob_key)
                data["max_blob_key"] = int(end_blob_key)
            except (ValueError, TypeError):
                raise serializers.ValidationError("Blob keys must be integers")

            max_blobs_allowed = self.context["max_blob_keys"]
            if int(end_blob_key) - int(start_blob_key) > max_blobs_allowed:
                raise serializers.ValidationError(f"Cannot request more than {max_blobs_allowed} blob keys at once")

        return data


def _length_prefix_blocks(blocks: list[bytes]) -> bytes:
    chunks = []
    for block in blocks:
        chunks.append(struct.pack(">I", len(block)))
        chunks.append(block)
    return b"".join(chunks)
