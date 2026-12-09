from dataclasses import field

from products.warehouse_sources.sources.sdk import IncrementalField, SortMode, frozen

BASE_URL = "https://api.heygen.com"


@frozen
class HeyGenEndpoint:
    path: str
    primary_key: str = "id"
    partition_key: str | None = "created_at"
    page_size: int = 100
    paginated: bool = True
    sort_mode: SortMode = "asc"
    params: dict[str, str] = field(default_factory=dict)
    scope: str


ENDPOINTS: dict[str, HeyGenEndpoint] = {
    "videos": HeyGenEndpoint(path="videos", scope="videos:read"),
    "video_translations": HeyGenEndpoint(path="video-translations", scope="translations:read"),
    "video_agent_sessions": HeyGenEndpoint(
        path="video-agents", primary_key="session_id", sort_mode="desc", scope="video_agent:read"
    ),
    "avatar_groups": HeyGenEndpoint(
        path="avatars", page_size=50, params={"ownership": "private"}, scope="avatars:read"
    ),
    "avatar_looks": HeyGenEndpoint(
        path="avatars/looks", page_size=50, partition_key=None, params={"ownership": "private"}, scope="avatars:read"
    ),
    "voices": HeyGenEndpoint(
        path="voices", primary_key="voice_id", partition_key=None, params={"type": "private"}, scope="voices:read"
    ),
    "templates": HeyGenEndpoint(path="templates", scope="templates:read"),
    "lipsyncs": HeyGenEndpoint(path="lipsyncs", scope="lipsync:read"),
    "ai_clipping": HeyGenEndpoint(path="ai-clipping", sort_mode="desc", scope="ai_clipping:read"),
    "hyperframes_renders": HeyGenEndpoint(
        path="hyperframes/renders", primary_key="render_id", sort_mode="desc", scope="hyperframes:read"
    ),
    "audio_voices": HeyGenEndpoint(
        path="models/audio/voices",
        primary_key="voice_id",
        sort_mode="desc",
        params={"type": "private"},
        scope="voices:read",
    ),
    "account": HeyGenEndpoint(
        path="users/me", primary_key="username", partition_key=None, paginated=False, scope="account:read"
    ),
}

# List endpoints have no server-side timestamp filters, so creation times cannot be sync cursors.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
