from collections.abc import Callable
from typing import Any

import pytest

from products.warehouse_sources.sources.bluesky._config import BlueskySourceConfig
from products.warehouse_sources.sources.bluesky.bluesky import BlueskyResumeConfig, thread_replies, validate_credentials
from products.warehouse_sources.sources.bluesky.source import PRIMARY_KEYS, BlueskySource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)


class TestValidateCredentials:
    @pytest.mark.parametrize("actor", ["jay.bsky.team", "@jay.bsky.team", " jay.bsky.team "])
    def test_valid_actor(self, actor: str) -> None:
        with scripted_network([ScriptedResponse(json={"did": "did:plc:abc"})]) as network:
            is_valid, message = validate_credentials(actor)

        assert (is_valid, message) == (True, None)
        assert len(network.requests_log) == 1
        assert network.requests_log[0].url == (
            "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=jay.bsky.team"
        )
        assert network.requests_log[0].method == "GET"

    @pytest.mark.parametrize(
        "response",
        [
            ScriptedResponse(status=400, body=b"<html>not json</html>"),
            ScriptedResponse(
                status=400,
                json={"error": "InvalidRequest", "message": "Invalid app.bsky.actor.getProfile params: bad actor"},
            ),
        ],
    )
    def test_bad_actor_returns_actionable_message(self, response: ScriptedResponse) -> None:
        with scripted_network([response]):
            is_valid, message = validate_credentials("missing.bsky.social")

        assert is_valid is False
        assert message == "That handle or DID couldn't be found on Bluesky. Check the spelling and try again."

    def test_unexpected_status_falls_back_to_generic_message(self) -> None:
        with scripted_network(always(ScriptedResponse(status=503, json={}))):
            is_valid, message = validate_credentials("jay.bsky.team")

        assert is_valid is False
        assert message == "Bluesky returned an unexpected error (503)."


class TestBlueskySourceResumeBehavior:
    """Run Bluesky resume behavior through the source pipeline."""

    @staticmethod
    def _driver(actor: str = "jay.bsky.team") -> SourceDriver:
        return SourceDriver(BlueskySource(), BlueskySourceConfig(actor=actor))

    @pytest.mark.parametrize(
        ("endpoint", "list_key", "item"),
        [
            ("Posts", "feed", {"post": {"uri": "at://x"}}),
            ("Followers", "followers", {"did": "did:plc:1"}),
            ("Follows", "follows", {"did": "did:plc:1"}),
            ("Lists", "lists", {"uri": "at://did:plc:1/app.bsky.graph.list/1"}),
        ],
    )
    def test_fresh_run_saves_cursor_after_each_non_terminal_page(
        self, endpoint: str, list_key: str, item: dict[str, Any]
    ) -> None:
        result = self._driver().run(
            endpoint,
            [
                ScriptedResponse(json={list_key: [item], "cursor": "cursor-1"}),
                ScriptedResponse(json={list_key: [item], "cursor": "cursor-2"}),
                ScriptedResponse(json={list_key: [item]}),
            ],
        )

        assert result.raised is None
        assert result.params("cursor") == [None, "cursor-1", "cursor-2"]
        assert result.saved_states == [
            BlueskyResumeConfig(cursor="cursor-1"),
            BlueskyResumeConfig(cursor="cursor-2"),
        ]

    def test_resume_seeds_paginator_with_saved_cursor(self) -> None:
        result = self._driver().run(
            "Followers",
            [ScriptedResponse(json={"followers": [{"did": "did:plc:1"}]})],
            resume_state=BlueskyResumeConfig(cursor="cursor-resumed"),
        )

        assert result.raised is None
        assert result.params("cursor") == ["cursor-resumed"]

    def test_does_not_load_state_when_cannot_resume(self) -> None:
        result = self._driver().run("Followers", [ScriptedResponse(json={"followers": [{"did": "did:plc:1"}]})])

        assert result.raised is None
        assert result.params("cursor") == [None]

    def test_profile_endpoint_is_a_single_page_and_never_saves_state(self) -> None:
        result = self._driver("@jay.bsky.team").run(
            "Profile", [ScriptedResponse(json={"did": "did:plc:1", "handle": "jay.bsky.team"})]
        )

        assert result.raised is None
        assert len(result.requests) == 1
        assert result.params("actor") == ["jay.bsky.team"]
        assert result.saved_states == []

    def test_posts_yields_flattened_post_objects(self) -> None:
        result = self._driver().run(
            "Posts",
            [ScriptedResponse(json={"feed": [{"post": {"uri": "at://x", "indexedAt": "2026-01-01T00:00:00Z"}}]})],
        )

        assert result.raised is None
        assert result.items == [[{"uri": "at://x", "indexedAt": "2026-01-01T00:00:00Z"}]]


PARENT_1 = "at://did:plc:abc/app.bsky.feed.post/1"
# A did:web AT-URI can carry a percent-encoded port, which must reach the API unchanged.
PARENT_2 = "at://did:web:example.com%3A8080/app.bsky.feed.post/2"

# Parent endpoint, its list key, and how one parent row wraps the URI.
POSTS_PARENT = ("getAuthorFeed", "feed", lambda uri: {"post": {"uri": uri}})
LISTS_PARENT = ("getLists", "lists", lambda uri: {"uri": uri})


def _fanout_script(
    parent: tuple[str, str, Callable[[str], dict[str, Any]]],
    child_param: str,
    list_key: str,
    child_row: Callable[[int], dict[str, Any]],
) -> Callable[[RecordedRequest], ScriptedResponse]:
    parent_path, parent_key, parent_row = parent

    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path.endswith(parent_path):
            if request.param("cursor") is None:
                return ScriptedResponse(json={parent_key: [parent_row(PARENT_1)], "cursor": "feed-2"})
            return ScriptedResponse(json={parent_key: [parent_row(PARENT_2)]})
        if request.param("cursor") is None:
            body: dict[str, Any] = {list_key: [child_row(1)]}
            if request.param(child_param) == PARENT_1:
                body["cursor"] = "child-2"
            return ScriptedResponse(json=body)
        return ScriptedResponse(json={list_key: [child_row(2)]})

    return respond


FANOUT_CASES = [
    (
        "Likes",
        POSTS_PARENT,
        "uri",
        "likes",
        lambda n: {"actor": {"did": f"did:plc:liker{n}"}, "indexedAt": "2026-01-01T00:00:00Z"},
        [(PARENT_1, "did:plc:liker1"), (PARENT_1, "did:plc:liker2"), (PARENT_2, "did:plc:liker1")],
    ),
    (
        "Quotes",
        POSTS_PARENT,
        "uri",
        "posts",
        lambda n: {"uri": f"at://did:plc:quoter/app.bsky.feed.post/{n}", "indexedAt": "2026-01-01T00:00:00Z"},
        [
            (PARENT_1, "at://did:plc:quoter/app.bsky.feed.post/1"),
            (PARENT_1, "at://did:plc:quoter/app.bsky.feed.post/2"),
            (PARENT_2, "at://did:plc:quoter/app.bsky.feed.post/1"),
        ],
    ),
    (
        "Reposts",
        POSTS_PARENT,
        "uri",
        "repostedBy",
        lambda n: {"did": f"did:plc:reposter{n}", "handle": f"reposter{n}.example.com"},
        [(PARENT_1, "did:plc:reposter1"), (PARENT_1, "did:plc:reposter2"), (PARENT_2, "did:plc:reposter1")],
    ),
    (
        "ListMembers",
        LISTS_PARENT,
        "list",
        "items",
        lambda n: {"uri": f"at://did:plc:abc/app.bsky.graph.listitem/{n}", "subject": {"did": f"did:plc:m{n}"}},
        [
            (PARENT_1, "at://did:plc:abc/app.bsky.graph.listitem/1"),
            (PARENT_1, "at://did:plc:abc/app.bsky.graph.listitem/2"),
            (PARENT_2, "at://did:plc:abc/app.bsky.graph.listitem/1"),
        ],
    ),
]
FANOUT_PARAMS = ("endpoint", "parent", "child_param", "list_key", "child_row", "expected_keys")


class TestBlueskyFanout:
    @staticmethod
    def _driver(actor: str = "jay.bsky.team") -> SourceDriver:
        return SourceDriver(BlueskySource(), BlueskySourceConfig(actor=actor))

    @pytest.mark.parametrize(FANOUT_PARAMS, FANOUT_CASES)
    def test_walks_every_post_and_child_page(
        self,
        endpoint: str,
        parent: tuple[str, str, Callable[[str], dict[str, Any]]],
        child_param: str,
        list_key: str,
        child_row: Callable[[int], dict[str, Any]],
        expected_keys: list[tuple[str, str]],
    ) -> None:
        result = self._driver().run(endpoint, _fanout_script(parent, child_param, list_key, child_row))

        assert result.raised is None
        assert [tuple(row[key] for key in PRIMARY_KEYS[endpoint]) for row in result.rows] == expected_keys
        child_requests = [r for r in result.requests if not r.path.endswith(parent[0])]
        assert [(r.param(child_param), r.param("cursor")) for r in child_requests] == [
            (PARENT_1, None),
            (PARENT_1, "child-2"),
            (PARENT_2, None),
        ]

    @pytest.mark.parametrize(FANOUT_PARAMS, FANOUT_CASES)
    @pytest.mark.parametrize(
        ("resume_state", "expected_child_requests", "expected_rows"),
        [
            (
                BlueskyResumeConfig(post_uri=PARENT_1, child_cursor="child-2"),
                [(PARENT_1, "child-2"), (PARENT_2, None)],
                slice(1, None),
            ),
            (BlueskyResumeConfig(feed_cursor="feed-2"), [(PARENT_2, None)], slice(2, None)),
        ],
    )
    def test_resume_continues_from_saved_position(
        self,
        endpoint: str,
        parent: tuple[str, str, Callable[[str], dict[str, Any]]],
        child_param: str,
        list_key: str,
        child_row: Callable[[int], dict[str, Any]],
        expected_keys: list[tuple[str, str]],
        resume_state: BlueskyResumeConfig,
        expected_child_requests: list[tuple[str, str | None]],
        expected_rows: slice,
    ) -> None:
        result = self._driver().run(
            endpoint, _fanout_script(parent, child_param, list_key, child_row), resume_state=resume_state
        )

        assert result.raised is None
        child_requests = [r for r in result.requests if not r.path.endswith(parent[0])]
        assert [(r.param(child_param), r.param("cursor")) for r in child_requests] == expected_child_requests
        assert [tuple(row[key] for key in PRIMARY_KEYS[endpoint]) for row in result.rows] == expected_keys[
            expected_rows
        ]

    @pytest.mark.parametrize(FANOUT_PARAMS, FANOUT_CASES)
    def test_saves_fixed_size_position_before_each_child_page(
        self,
        endpoint: str,
        parent: tuple[str, str, Callable[[str], dict[str, Any]]],
        child_param: str,
        list_key: str,
        child_row: Callable[[int], dict[str, Any]],
        expected_keys: list[tuple[str, str]],
    ) -> None:
        result = self._driver().run(endpoint, _fanout_script(parent, child_param, list_key, child_row))

        assert result.saved_states == [
            BlueskyResumeConfig(post_uri=PARENT_1, child_cursor="child-2"),
            BlueskyResumeConfig(feed_cursor="feed-2"),
        ]


def _thread_node(uri: str, *replies: dict[str, Any]) -> dict[str, Any]:
    return {
        "$type": "app.bsky.feed.defs#threadViewPost",
        "post": {"uri": uri, "indexedAt": "2026-01-01T00:00:00Z"},
        "replies": list(replies),
    }


def _reply_uri(name: str) -> str:
    return f"at://did:plc:replier/app.bsky.feed.post/{name}"


class TestThreadReplies:
    @pytest.mark.parametrize(
        ("thread", "expected"),
        [
            (_thread_node(PARENT_1), []),
            ({"$type": "app.bsky.feed.defs#notFoundPost", "uri": PARENT_1, "notFound": True}, []),
            (
                _thread_node(
                    PARENT_1,
                    _thread_node(_reply_uri("a"), _thread_node(_reply_uri("a1"), _thread_node(_reply_uri("a1x")))),
                    _thread_node(_reply_uri("b")),
                ),
                [
                    (_reply_uri("a"), PARENT_1, 1),
                    (_reply_uri("a1"), _reply_uri("a"), 2),
                    (_reply_uri("a1x"), _reply_uri("a1"), 3),
                    (_reply_uri("b"), PARENT_1, 1),
                ],
            ),
            (
                _thread_node(
                    PARENT_1,
                    {"$type": "app.bsky.feed.defs#blockedPost", "uri": _reply_uri("blocked"), "blocked": True},
                    {"$type": "app.bsky.feed.defs#notFoundPost", "uri": _reply_uri("gone"), "notFound": True},
                    _thread_node(_reply_uri("c")),
                ),
                [(_reply_uri("c"), PARENT_1, 1)],
            ),
        ],
    )
    def test_flattens_reply_tree_in_thread_order(
        self, thread: dict[str, Any], expected: list[tuple[str, str, int]]
    ) -> None:
        assert [(row["uri"], row["parent_uri"], row["depth"]) for row in thread_replies(thread)] == expected

    def test_deep_reply_chain_does_not_hit_the_recursion_limit(self) -> None:
        node = _thread_node(_reply_uri("1999"))
        for n in range(1998, -1, -1):
            node = _thread_node(_reply_uri(str(n)), node)

        rows = thread_replies(_thread_node(PARENT_1, node))

        assert len(rows) == 2000
        assert (rows[-1]["uri"], rows[-1]["parent_uri"], rows[-1]["depth"]) == (
            _reply_uri("1999"),
            _reply_uri("1998"),
            2000,
        )


class TestBlueskyReplies:
    @staticmethod
    def _script(first_post_thread: ScriptedResponse) -> Callable[[RecordedRequest], ScriptedResponse]:
        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("getAuthorFeed"):
                return ScriptedResponse(json={"feed": [{"post": {"uri": PARENT_1}}, {"post": {"uri": PARENT_2}}]})
            if request.param("uri") == PARENT_1:
                return first_post_thread
            return ScriptedResponse(json={"thread": _thread_node(PARENT_2, _thread_node(_reply_uri("x")))})

        return respond

    def test_reads_each_post_thread_with_the_full_reply_depth(self) -> None:
        thread = ScriptedResponse(json={"thread": _thread_node(PARENT_1, _thread_node(_reply_uri("y")))})

        result = SourceDriver(BlueskySource(), BlueskySourceConfig(actor="jay.bsky.team")).run(
            "Replies", self._script(thread)
        )

        assert result.raised is None
        assert [tuple(row[key] for key in PRIMARY_KEYS["Replies"]) for row in result.rows] == [
            (PARENT_1, _reply_uri("y")),
            (PARENT_2, _reply_uri("x")),
        ]
        thread_requests = [r for r in result.requests if r.path.endswith("getPostThread")]
        assert [
            (r.param("uri"), r.param("depth"), r.param("parentHeight"), r.param("limit")) for r in thread_requests
        ] == [
            (PARENT_1, "1000", "0", None),
            (PARENT_2, "1000", "0", None),
        ]

    @pytest.mark.parametrize(
        ("error", "expect_skip"),
        [
            ("NotFound", True),
            ("InvalidRequest", False),
        ],
    )
    def test_skips_only_a_post_deleted_before_its_thread_request(self, error: str, expect_skip: bool) -> None:
        missing = ScriptedResponse(status=400, json={"error": error, "message": "Post not found"})

        result = SourceDriver(BlueskySource(), BlueskySourceConfig(actor="jay.bsky.team")).run(
            "Replies", self._script(missing)
        )

        if expect_skip:
            assert result.raised is None
            assert [row["uri"] for row in result.rows] == [_reply_uri("x")]
        else:
            assert result.raised is not None
            assert "400 Client Error" in str(result.raised)
