from collections.abc import Mapping
from dataclasses import field
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, frozen

# Bluesky's public AppView (see `bluesky.py`). No auth is required for any of the endpoints below.
BASE_URL = "https://public.api.bsky.app"

ENDPOINTS = (
    "Profile",
    "Posts",
    "Followers",
    "Follows",
    "Likes",
    "Quotes",
    "Reposts",
    "Replies",
    "Lists",
    "ListMembers",
)


@frozen
class FanoutEndpoint:
    path: str
    data_selector: str
    # Column the parent's AT-URI lands in on each child row.
    parent_uri_column: str
    parent: Literal["Posts", "Lists"] = "Posts"
    # Query param that carries the parent's AT-URI.
    parent_param: str = "uri"
    params: Mapping[str, int] = field(default_factory=lambda: {"limit": 100})


# These tables call their endpoint once per row of their parent table, since each takes a single
# post or list URI.
FANOUT_ENDPOINTS: dict[str, FanoutEndpoint] = {
    "Likes": FanoutEndpoint(path="/xrpc/app.bsky.feed.getLikes", data_selector="likes", parent_uri_column="post_uri"),
    "Quotes": FanoutEndpoint(
        path="/xrpc/app.bsky.feed.getQuotes", data_selector="posts", parent_uri_column="quoted_post_uri"
    ),
    "Reposts": FanoutEndpoint(
        path="/xrpc/app.bsky.feed.getRepostedBy", data_selector="repostedBy", parent_uri_column="post_uri"
    ),
    # One unpaginated response holds the whole reply tree, so ask for the deepest tree the API
    # allows and no ancestors: the post itself is already a row of `Posts`.
    "Replies": FanoutEndpoint(
        path="/xrpc/app.bsky.feed.getPostThread",
        data_selector="thread",
        parent_uri_column="thread_post_uri",
        params={"depth": 1000, "parentHeight": 0},
    ),
    "ListMembers": FanoutEndpoint(
        path="/xrpc/app.bsky.graph.getList",
        data_selector="items",
        parent_uri_column="list_uri",
        parent="Lists",
        parent_param="list",
    ),
}

# None of these endpoints expose a server-side timestamp filter (e.g. `since`/`updated_after`) --
# they only support opaque cursor pagination -- so every table syncs as a full refresh. Per the
# incremental sync guidance, a client-side "stop when we've seen this id before" cursor would still
# walk every page on every run, so it isn't real incremental sync and isn't worth pretending here.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
