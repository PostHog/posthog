from collections.abc import Callable, Iterator
from typing import Any, Optional

from products.warehouse_sources.sources.bluesky.settings import BASE_URL, FANOUT_ENDPOINTS, FanoutEndpoint
from products.warehouse_sources.sources.sdk import (
    EndpointResource,
    JSONResponseCursorPaginator,
    Resource,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    create_response_hooks,
    frozen,
    make_tracked_session,
    rest_api_resource,
)


@frozen
class BlueskyResumeConfig:
    # Flat listings resume from the next page cursor.
    cursor: Optional[str] = None
    # Fan-out tables resume from a fixed-size position: the cursor of the parent page, the parent
    # on that page to continue from, and that parent's next child page. A list of finished parents
    # would grow with the account's history and be rewritten on every checkpoint. List fan-out uses
    # the same fields, with the lists page in `feed_cursor` and the list's AT-URI in `post_uri`.
    feed_cursor: Optional[str] = None
    post_uri: Optional[str] = None
    child_cursor: Optional[str] = None


def _cursor_paginator() -> JSONResponseCursorPaginator:
    # Bluesky returns the next cursor as a bare top-level `cursor` field (not nested, unlike the
    # `cursors.next` shape the paginator defaults to), echoed back as the `cursor` query param.
    return JSONResponseCursorPaginator(cursor_path="cursor", cursor_param="cursor")


_FEED_PATH = "/xrpc/app.bsky.feed.getAuthorFeed"
_FEED_DATA_SELECTOR = "feed[*].post"


def _feed_params(actor: str) -> dict[str, Any]:
    # `posts_no_replies` keeps this table to the author's own posts and reposts,
    # matching what most brand/marketing tracking cares about (own content, not
    # every reply the account has made).
    return {"actor": actor, "limit": 100, "filter": "posts_no_replies"}


_LISTS_PATH = "/xrpc/app.bsky.graph.getLists"
_LISTS_DATA_SELECTOR = "lists"


def _lists_params(actor: str) -> dict[str, Any]:
    return {"actor": actor, "limit": 100}


_PARENTS: dict[str, tuple[str, str, Callable[[str], dict[str, Any]]]] = {
    "Posts": (_FEED_PATH, _FEED_DATA_SELECTOR, _feed_params),
    "Lists": (_LISTS_PATH, _LISTS_DATA_SELECTOR, _lists_params),
}


def get_resource(name: str, actor: str) -> EndpointResource:
    resources: dict[str, EndpointResource] = {
        "Profile": {
            "name": "Profile",
            "table_name": "profile",
            "write_disposition": "replace",
            "table_format": "delta",
            "endpoint": {
                "path": "/xrpc/app.bsky.actor.getProfile",
                "params": {"actor": actor},
                "data_selector": "$",
                "paginator": SinglePagePaginator(),
            },
        },
        "Posts": {
            "name": "Posts",
            "table_name": "posts",
            "write_disposition": "replace",
            "table_format": "delta",
            "endpoint": {
                "path": _FEED_PATH,
                "params": _feed_params(actor),
                "data_selector": _FEED_DATA_SELECTOR,
                "paginator": _cursor_paginator(),
            },
        },
        "Followers": {
            "name": "Followers",
            "table_name": "followers",
            "write_disposition": "replace",
            "table_format": "delta",
            "endpoint": {
                "path": "/xrpc/app.bsky.graph.getFollowers",
                "params": {"actor": actor, "limit": 100},
                "data_selector": "followers",
                "paginator": _cursor_paginator(),
            },
        },
        "Follows": {
            "name": "Follows",
            "table_name": "follows",
            "write_disposition": "replace",
            "table_format": "delta",
            "endpoint": {
                "path": "/xrpc/app.bsky.graph.getFollows",
                "params": {"actor": actor, "limit": 100},
                "data_selector": "follows",
                "paginator": _cursor_paginator(),
            },
        },
        "Lists": {
            "name": "Lists",
            "table_name": "lists",
            "write_disposition": "replace",
            "table_format": "delta",
            "endpoint": {
                "path": _LISTS_PATH,
                "params": _lists_params(actor),
                "data_selector": _LISTS_DATA_SELECTOR,
                "paginator": _cursor_paginator(),
            },
        },
    }
    return resources[name]


def thread_replies(thread: dict[str, Any]) -> list[dict[str, Any]]:
    # A stack, not recursion: a reply chain can be up to 1000 levels deep.
    rows: list[dict[str, Any]] = []
    root_uri = (thread.get("post") or {}).get("uri")
    stack = [(reply, root_uri, 1) for reply in reversed(thread.get("replies") or [])]
    while stack:
        node, parent_uri, depth = stack.pop()
        post = node.get("post")
        # Deleted and blocked replies come back without a post, and without their own replies.
        if not isinstance(post, dict):
            continue
        rows.append({**post, "parent_uri": parent_uri, "depth": depth})
        stack.extend((reply, post.get("uri"), depth + 1) for reply in reversed(node.get("replies") or []))
    return rows


def _fanout_rows(
    endpoint: str, config: FanoutEndpoint, parent_uri: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if endpoint == "Replies":
        rows = [reply for thread in rows for reply in thread_replies(thread)]
    for row in rows:
        row[config.parent_uri_column] = parent_uri
        if endpoint == "Likes":
            # A like row has no id of its own, so the liker's DID keys it within the post.
            actor = row.get("actor") or {}
            row["actor_did"] = actor.get("did")
    return rows


# A post deleted between the feed page and its thread request answers 400 NotFound.
_SKIP_MISSING_POST_HOOKS: Optional[dict[str, Any]] = create_response_hooks(
    [{"status_code": 400, "json_field": "error", "json_values": ["NotFound"], "action": "ignore"}],
    resource_name="Replies",
)


def _cursor_from_state(state: Optional[dict[str, Any]]) -> Optional[str]:
    cursor = (state or {}).get("cursor")
    return str(cursor) if cursor else None


def fanout_rows(
    actor: str,
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[BlueskyResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    config = FANOUT_ENDPOINTS[endpoint]
    parent_path, parent_data_selector, parent_params = _PARENTS[config.parent]
    hooks = _SKIP_MISSING_POST_HOOKS if endpoint == "Replies" else None
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    page_cursor = resume.feed_cursor if resume else None
    resume_post = resume.post_uri if resume else None
    resume_child_cursor = resume.child_cursor if resume else None
    # A repost of the account's own post puts the same post in the feed twice.
    seen: set[str] = set()

    next_feed: dict[str, Optional[str]] = {}
    next_child: dict[str, Optional[str]] = {}

    def remember_feed(state: Optional[dict[str, Any]], has_next: bool) -> None:
        next_feed["cursor"] = _cursor_from_state(state)

    def remember_child(state: Optional[dict[str, Any]], has_next: bool) -> None:
        next_child["cursor"] = _cursor_from_state(state)

    client = RESTClient(base_url=BASE_URL)
    try:
        for parents in client.paginate(
            path=parent_path,
            params=parent_params(actor),
            paginator=_cursor_paginator(),
            data_selector=parent_data_selector,
            initial_paginator_state={"cursor": page_cursor} if page_cursor else None,
            page_state_hook=remember_feed,
        ):
            next_page_cursor = next_feed.get("cursor")
            uris = [parent["uri"] for parent in parents]
            start = uris.index(resume_post) if resume_post in uris else 0
            for index in range(start, len(uris)):
                uri = uris[index]
                if uri in seen:
                    continue
                seen.add(uri)

                if index + 1 < len(uris):
                    after_post: Optional[BlueskyResumeConfig] = BlueskyResumeConfig(
                        feed_cursor=page_cursor, post_uri=uris[index + 1]
                    )
                elif next_page_cursor:
                    after_post = BlueskyResumeConfig(feed_cursor=next_page_cursor)
                else:
                    after_post = None

                child_cursor = resume_child_cursor if uri == resume_post else None
                for rows in client.paginate(
                    path=config.path,
                    params={config.parent_param: uri, **config.params},
                    paginator=_cursor_paginator(),
                    data_selector=config.data_selector,
                    hooks=hooks,
                    initial_paginator_state={"cursor": child_cursor} if child_cursor else None,
                    page_state_hook=remember_child,
                ):
                    if next_child.get("cursor"):
                        resumable_source_manager.save_state(
                            BlueskyResumeConfig(
                                feed_cursor=page_cursor, post_uri=uri, child_cursor=next_child["cursor"]
                            )
                        )
                    elif after_post is not None:
                        resumable_source_manager.save_state(after_post)

                    rows = _fanout_rows(endpoint, config, uri, rows)
                    if rows:
                        yield rows
                    else:
                        resumable_source_manager.safe_point()
                # A thread request that the hooks ignore ends with no page.
                resumable_source_manager.safe_point()

            resume_post = None
            resume_child_cursor = None
            page_cursor = next_page_cursor
            resumable_source_manager.safe_point()
    finally:
        client.session.close()


def bluesky_source(
    actor: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BlueskyResumeConfig],
) -> Resource:
    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    config: RESTAPIConfig = {
        "client": {"base_url": BASE_URL},
        "resources": [get_resource(endpoint, actor)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resume_config is not None and resume_config.cursor:
        initial_paginator_state = {"cursor": resume_config.cursor}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's a next page to resume to; the Redis TTL handles cleanup on
        # completion, and the single-page Profile endpoint never produces a cursor here.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(BlueskyResumeConfig(cursor=str(state["cursor"])))

    return rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value=None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )


def normalize_actor(actor: str) -> str:
    # Bluesky shows handles as "@name", but the API rejects the "@" as an invalid AT identifier.
    return actor.strip().removeprefix("@")


def validate_credentials(actor: str) -> tuple[bool, str | None]:
    session = make_tracked_session()
    response = session.get(f"{BASE_URL}/xrpc/app.bsky.actor.getProfile", params={"actor": normalize_actor(actor)})
    if response.status_code == 200:
        return True, None

    # Bluesky's 400 messages name XRPC params ("Invalid app.bsky.actor.getProfile params: ..."),
    # which tell the user nothing about which field to fix.
    if response.status_code == 400:
        return False, "That handle or DID couldn't be found on Bluesky. Check the spelling and try again."

    try:
        message = response.json().get("message")
    except ValueError:
        message = None
    return False, message or f"Bluesky returned an unexpected error ({response.status_code})."
