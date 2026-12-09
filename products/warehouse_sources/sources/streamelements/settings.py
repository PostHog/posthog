from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, ResponseAction, incremental_field

# Vendor API versions. The label is the base-URL segment (kappa/<version>): v3 serves every
# endpoint this source reads at the same paths as v2 and only adds a giveaways collection we
# don't sync, so the version is a pure base-URL switch with identical response shapes.
STREAMELEMENTS_V2 = "v2"
STREAMELEMENTS_V3 = "v3"
SUPPORTED_VERSIONS = (STREAMELEMENTS_V2, STREAMELEMENTS_V3)
DEFAULT_VERSION = STREAMELEMENTS_V3


def streamelements_base_url(api_version: str) -> str:
    return f"https://api.streamelements.com/kappa/{api_version}"


# Documented cap for tips/activities list endpoints (limit must be 1-100).
DEFAULT_PAGE_SIZE = 100
# Song request history rejects limits above 100 with a 400.
SONG_REQUEST_PAGE_SIZE = 100
# Contest history rejects limits above 50 with a 400.
CONTEST_HISTORY_PAGE_SIZE = 50
# Chat stats caps each top list (chatters, commands, emotes) at 100 entries.
CHAT_STATS_LIST_SIZE = 100
# Points leaderboards accept bigger pages: verified live that limit=1000 returns rows while
# larger values silently return an empty list.
LEADERBOARD_PAGE_SIZE = 1000

# The activity feed only returns events whose type is listed, so ask for every documented type.
ACTIVITY_TYPES = [
    "follow",
    "tip",
    "host",
    "cheer",
    "raid",
    "subscriber",
    "sponsor",
    "superchat",
    "redemption",
    "merch",
]

# How an endpoint is fetched. Routed on in `streamelements.py:streamelements_source`.
#   "offset"     -> limit/offset pagination, optionally unwrapping a body key via data_selector
#   "activities" -> GET /activities/{channel}, paged by walking the `before` datetime bound down
#   "single"     -> whole result in one un-paginated response
EndpointKind = Literal["offset", "activities", "single"]


@dataclass(frozen=False)
class StreamElementsEndpointConfig:
    name: str
    # "{channel}" and "{username}" are replaced with the channel id and username from GET /channels/me.
    path: str
    kind: EndpointKind
    primary_keys: list[str] = field(default_factory=lambda: ["_id"])
    # Body key the row list is wrapped under (e.g. {"docs": [...]}); None for bare-array bodies.
    data_selector: Optional[str] = None
    # jsonpath of the grand-total count in wrapped responses, used to stop offset pagination.
    total_path: Optional[str] = None
    # False only for endpoints returning a single object rather than a list of rows.
    returns_list: bool = True
    # Stable (never-changing) datetime field used for datetime partitioning.
    partition_key: Optional[str] = None
    page_size: int = DEFAULT_PAGE_SIZE
    # Static query params sent on every request.
    params: dict[str, Any] = field(default_factory=dict)
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    response_actions: list[ResponseAction] = field(default_factory=list)

    @property
    def supports_incremental(self) -> bool:
        return len(self.incremental_fields) > 0


STREAMELEMENTS_ENDPOINTS: dict[str, StreamElementsEndpointConfig] = {
    "tips": StreamElementsEndpointConfig(
        name="tips",
        path="/tips/{channel}",
        kind="offset",
        data_selector="docs",
        total_path="total",
        partition_key="createdAt",
        # createdAt ascending is a documented sort value, keeping offset pages stable while
        # new tips arrive mid-sync and letting the incremental watermark advance per batch.
        params={"sort": "createdAt"},
        incremental_fields=[incremental_field("createdAt")],
    ),
    "activities": StreamElementsEndpointConfig(
        name="activities",
        path="/activities/{channel}",
        kind="activities",
        partition_key="createdAt",
        # The bounds and origin are required even when defaults would do; origin is any
        # caller-chosen identifier.
        params={
            "types": ACTIVITY_TYPES,
            "mincheer": 0,
            "minhost": 0,
            "minsub": 0,
            "mintip": 0,
            "origin": "posthog",
        },
        incremental_fields=[incremental_field("createdAt")],
    ),
    "store_redemptions": StreamElementsEndpointConfig(
        name="store_redemptions",
        path="/store/{channel}/redemptions",
        kind="offset",
        data_selector="docs",
        total_path="total",
        partition_key="createdAt",
    ),
    "store_items": StreamElementsEndpointConfig(
        name="store_items",
        path="/store/{channel}/items",
        kind="offset",
    ),
    "points_leaderboard": StreamElementsEndpointConfig(
        name="points_leaderboard",
        path="/points/{channel}/top",
        kind="offset",
        data_selector="users",
        total_path="_total",
        primary_keys=["username"],
        page_size=LEADERBOARD_PAGE_SIZE,
    ),
    "points_alltime_leaderboard": StreamElementsEndpointConfig(
        name="points_alltime_leaderboard",
        path="/points/{channel}/alltime",
        kind="offset",
        data_selector="users",
        total_path="_total",
        primary_keys=["username"],
        page_size=LEADERBOARD_PAGE_SIZE,
    ),
    "watchtime_leaderboard": StreamElementsEndpointConfig(
        name="watchtime_leaderboard",
        path="/points/{channel}/watchtime",
        kind="offset",
        data_selector="users",
        total_path="_total",
        primary_keys=["username"],
        page_size=LEADERBOARD_PAGE_SIZE,
    ),
    "song_request_history": StreamElementsEndpointConfig(
        name="song_request_history",
        # Singular "songrequest": the plural path returns 404.
        path="/songrequest/{channel}/history",
        kind="offset",
        data_selector="history",
        total_path="total",
        partition_key="createdAt",
        # Newest first, with no sort or time filter params, so full refresh only.
        page_size=SONG_REQUEST_PAGE_SIZE,
    ),
    "contest_history": StreamElementsEndpointConfig(
        name="contest_history",
        path="/contests/{channel}/history",
        kind="offset",
        data_selector="docs",
        total_path="_total",
        partition_key="createdAt",
        # Newest first, with no sort or time filter params, so full refresh only.
        page_size=CONTEST_HISTORY_PAGE_SIZE,
    ),
    "chat_stats": StreamElementsEndpointConfig(
        name="chat_stats",
        path="/chatstats/{username}/stats",
        kind="single",
        returns_list=False,
        primary_keys=["channel"],
        params={"limit": CHAT_STATS_LIST_SIZE},
        # A channel that has no chat stats answers this 404. An unknown route answers "Not found",
        # which must still fail.
        response_actions=[{"status_code": 404, "content": "No channel was found", "action": "ignore"}],
    ),
    "bot_commands": StreamElementsEndpointConfig(
        name="bot_commands",
        path="/bot/commands/{channel}",
        kind="single",
    ),
    "bot_timers": StreamElementsEndpointConfig(
        name="bot_timers",
        path="/bot/timers/{channel}",
        kind="single",
    ),
    "channel": StreamElementsEndpointConfig(
        name="channel",
        path="/channels/me",
        kind="single",
        returns_list=False,
    ),
    "session": StreamElementsEndpointConfig(
        name="session",
        path="/sessions/{channel}",
        kind="single",
        returns_list=False,
    ),
}

ENDPOINTS = tuple(STREAMELEMENTS_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in STREAMELEMENTS_ENDPOINTS.items()
}
