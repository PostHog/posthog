from collections.abc import Iterator
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

import requests
import responses
from parameterized import parameterized

from posthog.integrations import IntegrationInUse, IntegrationManager

from products.business_knowledge.backend import logic, notion
from products.business_knowledge.backend.api.notion_serializers import CreateNotionSourceSerializer
from products.business_knowledge.backend.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeSource,
    RefreshStatus,
    SafetyVerdict,
    SourceStatus,
)

NOTION_API_URL = "https://api.notion.com"

_TOKEN = "ntn_test_token_0000"
_SYNC_TIME = "2026-03-01T12:00:00Z"
_OLD_EDIT = "2026-02-01T09:00:00.000Z"
_NEW_EDIT = "2026-02-20T09:00:00.000Z"


def _text(content: str) -> list[dict[str, Any]]:
    return [{"plain_text": content, "href": None}]


def _block(kind: str, content: str = "", **payload: Any) -> dict[str, Any]:
    return {"id": f"block-{kind}", "type": kind, "has_children": False, kind: {"rich_text": _text(content), **payload}}


def _page(page_id: str, title: str, edited: str = _OLD_EDIT, properties_text: str = "") -> notion.NotionPage:
    return notion.NotionPage(
        id=page_id,
        url=f"https://www.notion.so/{title.replace(' ', '-')}-{page_id}",
        title=title,
        last_edited_time=edited,
        properties_text=properties_text,
    )


class TestNotionRendering(SimpleTestCase):
    @parameterized.expand(
        [
            ("heading", [_block("heading_2", "Refunds")], "## Refunds"),
            ("todo", [_block("to_do", "Reply to customer", checked=True)], "- [x] Reply to customer"),
            ("code", [_block("code", "posthog.capture()", language="js")], "```js\nposthog.capture()\n```"),
            (
                "link_in_text",
                [
                    {
                        "type": "paragraph",
                        "paragraph": {"rich_text": [{"plain_text": "the docs", "href": "https://example.com/docs"}]},
                    }
                ],
                "[the docs](https://example.com/docs)",
            ),
            (
                "nested_list",
                [{**_block("bulleted_list_item", "Parent"), "_children": [_block("bulleted_list_item", "Child")]}],
                "- Parent\n  - Child",
            ),
            (
                "table",
                [
                    {
                        "type": "table",
                        "table": {},
                        "_children": [
                            {"type": "table_row", "table_row": {"cells": [_text("Plan"), _text("Price")]}},
                            {"type": "table_row", "table_row": {"cells": [_text("Team"), _text("$20")]}},
                        ],
                    }
                ],
                "| Plan | Price |\n| Team | $20 |",
            ),
            ("subpage_is_left_to_its_own_document", [{"type": "child_page", "child_page": {"title": "Other"}}], ""),
            ("unknown_block_keeps_its_text", [_block("callout", "Check the plan first")], "Check the plan first"),
        ]
    )
    def test_render_blocks(self, _name: str, blocks: list[dict[str, Any]], expected: str) -> None:
        assert notion.render_blocks(blocks) == expected

    def test_database_row_properties_become_text(self) -> None:
        page = notion.page_from_search_result(
            {
                "id": "page-1",
                "url": "https://www.notion.so/Login-loop-page-1",
                "last_edited_time": _OLD_EDIT,
                "properties": {
                    "Name": {"type": "title", "title": _text("Login loop")},
                    "Status": {"type": "status", "status": {"name": "Resolved"}},
                    "Tags": {"type": "multi_select", "multi_select": [{"name": "auth"}, {"name": "sso"}]},
                    "Resolved on": {"type": "date", "date": {"start": "2026-01-05", "end": None}},
                    "Escalated": {"type": "checkbox", "checkbox": False},
                    "Related": {"type": "relation", "relation": [{"id": "page-9"}]},
                    "Notes": {"type": "rich_text", "rich_text": []},
                },
            }
        )
        assert page.title == "Login loop"
        assert page.properties_text == "Status: Resolved\nTags: auth, sso\nResolved on: 2026-01-05\nEscalated: No"

    def test_title_longer_than_the_document_column_is_cut(self) -> None:
        page = notion.page_from_search_result(
            {"id": "page-1", "properties": {"Name": {"type": "title", "title": _text("t" * 600)}}}
        )
        assert len(page.title) == 512


class TestNotionClient(SimpleTestCase):
    def setUp(self) -> None:
        self.sleeps: list[float] = []
        self.notion_client = notion.NotionClient(_TOKEN, sleep=self.sleeps.append, clock=lambda: 0.0)

    @responses.activate
    def test_rate_limited_request_waits_for_retry_after_then_succeeds(self) -> None:
        url = f"{NOTION_API_URL}/v1/blocks/page-1/children"
        responses.add(responses.GET, url, status=429, headers={"Retry-After": "300"})
        responses.add(responses.GET, url, json={"results": [_block("paragraph", "Hello")], "has_more": False})

        assert self.notion_client.page_markdown("page-1") == "Hello"
        assert 300.0 in self.sleeps
        assert responses.calls[0].request.headers["Authorization"] == f"Bearer {_TOKEN}"

    @responses.activate
    def test_sheds_past_the_http_retry_count_wait_for_the_budget_then_succeed(self) -> None:
        url = f"{NOTION_API_URL}/v1/blocks/page-1/children"
        responses.add(responses.GET, url, json={"results": [_block("paragraph", "Hello")], "has_more": False})
        sheds = notion.NOTION_MAX_ATTEMPTS + 1

        with patch("posthog.egress.notion.transport.consume_notion_sync", side_effect=[False] * sheds + [True]):
            assert self.notion_client.page_markdown("page-1") == "Hello"
        assert self.sleeps.count(notion.NOTION_BUDGET_WAIT_SECONDS) == sheds
        assert len(responses.calls) == 1

    @responses.activate
    def test_read_timeout_is_sent_again(self) -> None:
        url = f"{NOTION_API_URL}/v1/blocks/page-1/children"
        responses.add(responses.GET, url, body=requests.ReadTimeout())
        responses.add(responses.GET, url, json={"results": [_block("paragraph", "Hello")], "has_more": False})

        assert self.notion_client.page_markdown("page-1") == "Hello"
        assert len(responses.calls) == 2

    @parameterized.expand([("redirect_not_followed", 304), ("outside_http_range", 600)])
    @responses.activate
    def test_status_outside_2xx_is_not_read_as_a_result(self, _name: str, status: int) -> None:
        url = f"{NOTION_API_URL}/v1/blocks/page-1/children"
        responses.add(responses.GET, url, status=status, json={"object": "error"})

        with self.assertRaises(notion.NotionError):
            self.notion_client.page_markdown("page-1")

    @parameterized.expand(
        [
            (401, notion.INVALID_TOKEN_MESSAGE),
            (403, notion.MISSING_CAPABILITIES_MESSAGE),
        ]
    )
    @responses.activate
    def test_refused_token_raises_auth_error_without_retry(self, status: int, message: str) -> None:
        responses.add(responses.GET, f"{NOTION_API_URL}/v1/users/me", status=status, json={})

        with self.assertRaisesMessage(notion.NotionAuthError, message):
            self.notion_client.check_token()
        assert len(responses.calls) == 1

    @responses.activate
    def test_token_check_makes_one_attempt_and_never_waits(self) -> None:
        responses.add(responses.GET, f"{NOTION_API_URL}/v1/users/me", status=429, headers={"Retry-After": "60"})

        with self.assertRaises(notion.NotionError):
            self.notion_client.check_token()
        assert len(responses.calls) == 1
        assert self.sleeps == []

    @parameterized.expand(
        [
            ("workspace_name", {"name": "Docs bot", "bot": {"workspace_name": " Acme "}}, "Acme"),
            ("bot_name", {"name": "Docs bot", "bot": {}}, "Docs bot"),
            ("no_name", {"bot": {"workspace_name": None}}, ""),
        ]
    )
    @responses.activate
    def test_token_check_returns_the_name_notion_gives(self, _name: str, body: dict[str, Any], expected: str) -> None:
        responses.add(responses.GET, f"{NOTION_API_URL}/v1/users/me", json=body)

        assert self.notion_client.check_token() == expected

    def test_token_that_cannot_be_a_header_is_refused_without_a_wait(self) -> None:
        client = notion.NotionClient("ntn_a\nb", sleep=self.sleeps.append, clock=lambda: 0.0)

        with self.assertRaises(notion.NotionAuthError):
            client.check_token()
        assert self.sleeps == []

    @parameterized.expand(
        [
            ("past_the_deadline", 100.0, "300", notion.NotionDeadlineError),
            ("over_the_longest_retry_after", None, "900", notion.NotionError),
        ]
    )
    @responses.activate
    def test_wait_the_client_will_not_take_stops_it_at_once(
        self, _name: str, deadline: float | None, retry_after: str, expected_error: type[Exception]
    ) -> None:
        client = notion.NotionClient(_TOKEN, deadline=deadline, sleep=self.sleeps.append, clock=lambda: 0.0)
        url = f"{NOTION_API_URL}/v1/blocks/page-1/children"
        responses.add(responses.GET, url, status=429, headers={"Retry-After": retry_after})

        with self.assertRaises(expected_error):
            client.page_markdown("page-1")
        assert self.sleeps == []
        assert len(responses.calls) == 1

    @responses.activate
    def test_page_over_the_byte_budget_is_refused(self) -> None:
        client = notion.NotionClient(_TOKEN, max_page_bytes=200, sleep=self.sleeps.append, clock=lambda: 0.0)
        responses.add(
            responses.GET,
            f"{NOTION_API_URL}/v1/blocks/page-1/children",
            json={"results": [_block("paragraph", "x" * 500)], "has_more": False},
        )

        with self.assertRaises(notion.NotionPageTooLargeError):
            client.page_markdown("page-1")

    @responses.activate
    def test_page_with_more_blocks_than_the_request_budget_is_refused(self) -> None:
        responses.add(
            responses.GET,
            f"{NOTION_API_URL}/v1/blocks/page-1/children",
            json={"results": [_block("paragraph", "Part")], "has_more": True, "next_cursor": "more"},
        )

        with (
            patch.object(notion, "NOTION_MAX_BLOCK_REQUESTS_PER_PAGE", 2),
            self.assertRaises(notion.NotionPageTooLargeError),
        ):
            self.notion_client.page_markdown("page-1")
        assert len(responses.calls) == 2

    @responses.activate
    def test_listing_follows_cursors_skips_trash_and_stops_at_limit(self) -> None:
        def result(page_id: str, **extra: Any) -> dict[str, Any]:
            return {"id": page_id, "url": "", "last_edited_time": _OLD_EDIT, "properties": {}, **extra}

        url = f"{NOTION_API_URL}/v1/search"
        responses.add(
            responses.POST,
            url,
            json={"results": [result("a"), result("trashed", in_trash=True)], "has_more": True, "next_cursor": "c2"},
        )
        responses.add(
            responses.POST,
            url,
            json={"results": [result("b"), result("c")], "has_more": True, "next_cursor": "c3"},
        )

        assert [page.id for page in self.notion_client.iter_pages(limit=2)] == ["a", "b"]
        assert len(responses.calls) == 2

    @responses.activate
    def test_block_that_notion_refuses_to_expand_keeps_the_rest_of_the_page(self) -> None:
        base = f"{NOTION_API_URL}/v1/blocks"
        synced = {"id": "synced-1", "type": "synced_block", "has_children": True, "synced_block": {}}
        responses.add(
            responses.GET,
            f"{base}/page-1/children",
            json={"results": [synced, _block("paragraph", "Still here")], "has_more": False},
        )
        responses.add(responses.GET, f"{base}/synced-1/children", status=400, json={})

        assert self.notion_client.page_markdown("page-1") == "Still here"


class TestCreateNotionSourceSerializer(SimpleTestCase):
    @parameterized.expand([("blank", "   "), ("embedded_newline", "ntn_a\nb"), ("embedded_space", "ntn_a b")])
    def test_token_that_cannot_be_a_header_is_rejected(self, _name: str, token: str) -> None:
        serializer = CreateNotionSourceSerializer(data={"name": "Wiki", "notion_token": token})

        assert not serializer.is_valid()
        assert "notion_token" in serializer.errors


class _FakeNotionClient:
    def __init__(self) -> None:
        self.pages: list[notion.NotionPage] = []
        self.bodies: dict[str, str] = {}
        self.error: notion.NotionError | None = None
        self.tokens: list[str] = []
        self.fetched: list[str] = []
        self.workspace_name = "Acme"

    def __call__(self, token: str, **_kwargs: Any) -> "_FakeNotionClient":
        self.tokens.append(token)
        return self

    def check_token(self) -> str:
        if self.error is not None:
            raise self.error
        return self.workspace_name

    def iter_pages(self, *, limit: int) -> Iterator[notion.NotionPage]:
        if self.error is not None:
            raise self.error
        yield from self.pages[:limit]

    def page_markdown(self, page_id: str) -> str:
        self.fetched.append(page_id)
        return self.bodies[page_id]


class TestNotionSourceSync(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.fake = _FakeNotionClient()
        self.enterContext(patch.object(logic.notion, "NotionClient", self.fake))
        self.traveller = self.enterContext(time_machine.travel(_SYNC_TIME, tick=False))

    def _synced_source(self) -> KnowledgeSource:
        source = logic.claim_notion_source(team_id=self.team.id, created_by_id=self.user.id, name="Wiki", token=_TOKEN)
        synced = logic.ingest_source(source_id=source.id, team_id=self.team.id)
        assert synced is not None
        return synced

    def _live_documents(self, source: KnowledgeSource) -> dict[str, KnowledgeDocument]:
        documents = KnowledgeDocument.objects.unscoped().filter(source=source, tombstoned_at__isnull=True)
        return {document.stable_id: document for document in documents}

    def test_first_sync_indexes_every_shared_page_with_the_stored_token(self) -> None:
        self.fake.pages = [_page("p1", "Refund policy"), _page("p2", "Login loop", properties_text="Status: Resolved")]
        self.fake.bodies = {"p1": "Refunds take five days.", "p2": "Clear the SSO cookie."}

        source = self._synced_source()

        assert source.status == SourceStatus.READY
        assert self.fake.tokens == [_TOKEN, _TOKEN]
        documents = self._live_documents(source)
        assert documents["p1"].title == "Refund policy"
        assert documents["p1"].url == "https://www.notion.so/Refund-policy-p1"
        assert documents["p2"].content == "Login loop\n\nStatus: Resolved\n\nClear the SSO cookie."
        assert KnowledgeChunk.objects.unscoped().filter(source=source).count() == 2

    def test_refresh_fetches_only_changed_pages_and_tombstones_removed_ones(self) -> None:
        self.fake.pages = [
            _page("kept", "Kept"),
            _page("edited", "Edited"),
            _page("renamed", "Old name"),
            _page("cleared", "Cleared"),
            _page("removed", "Removed"),
        ]
        self.fake.bodies = {
            "kept": "Same text.",
            "edited": "Old text.",
            "renamed": "Stable text.",
            "cleared": "Deleted soon.",
            "removed": "Gone soon.",
        }
        source = self._synced_source()
        edited_document_id = self._live_documents(source)["edited"].id

        self.fake.fetched.clear()
        self.fake.pages = [
            _page("kept", "Kept"),
            _page("edited", "Edited", edited=_NEW_EDIT),
            _page("renamed", "New name", edited=_NEW_EDIT),
            _page("cleared", "Cleared", edited=_NEW_EDIT),
            _page("added", "Added"),
        ]
        self.fake.bodies = {"edited": "New text.", "renamed": "Stable text.", "cleared": "", "added": "Brand new."}
        refreshed = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert refreshed is not None
        assert refreshed.last_refresh_status == RefreshStatus.SUCCESS
        assert sorted(self.fake.fetched) == ["added", "cleared", "edited", "renamed"]
        documents = self._live_documents(source)
        assert sorted(documents) == ["added", "edited", "kept", "renamed"]
        assert documents["edited"].id == edited_document_id
        assert documents["edited"].content == "Edited\n\nNew text."
        assert documents["renamed"].title == "New name"
        assert documents["renamed"].url == "https://www.notion.so/New-name-renamed"
        for page_id in ("removed", "cleared"):
            gone = KnowledgeDocument.objects.unscoped().get(source=source, stable_id=page_id)
            assert gone.tombstoned_at is not None
            assert not KnowledgeChunk.objects.unscoped().filter(document_id=gone.id).exists()

    def test_page_edited_just_before_the_sync_is_fetched_again(self) -> None:
        self.fake.pages = [_page("p1", "Draft", edited="2026-03-01T11:59:30.000Z")]
        self.fake.bodies = {"p1": "First words."}
        source = self._synced_source()

        self.fake.fetched.clear()
        self.fake.bodies = {"p1": "First words. More words in the same minute."}
        self.traveller.shift(3600)
        logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert self.fake.fetched == ["p1"]
        assert self._live_documents(source)["p1"].content == "Draft\n\nFirst words. More words in the same minute."

    @parameterized.expand(
        [
            ("notion_is_down_so_pages_stay_searchable", notion.NotionError("down"), SourceStatus.READY),
            ("token_is_revoked_so_pages_leave_search", notion.NotionAuthError("refused"), SourceStatus.ERROR),
        ]
    )
    def test_failed_refresh(self, _name: str, error: notion.NotionError, expected_status: str) -> None:
        self.fake.pages = [_page("p1", "Refund policy")]
        self.fake.bodies = {"p1": "Refunds take five days."}
        source = self._synced_source()
        KnowledgeDocument.objects.unscoped().filter(source=source).update(safety_verdict=SafetyVerdict.SAFE)

        self.fake.error = error
        refreshed = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert refreshed is not None
        assert refreshed.status == expected_status
        assert refreshed.last_refresh_status == RefreshStatus.ERROR
        assert refreshed.last_refresh_error == str(error)
        assert logic.has_ready_sources(self.team.id) == (expected_status == SourceStatus.READY)

    def test_refused_source_stays_out_of_search_until_notion_serves_a_sync(self) -> None:
        self.fake.pages = [_page("p1", "Refund policy")]
        self.fake.bodies = {"p1": "Refunds take five days."}
        source = self._synced_source()
        KnowledgeDocument.objects.unscoped().filter(source=source).update(safety_verdict=SafetyVerdict.SAFE)

        self.fake.error = notion.NotionAuthError("refused")
        logic.refresh_source(source_id=source.id, team_id=self.team.id)
        self.fake.error = notion.NotionError("down")
        after_outage = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert after_outage is not None
        assert after_outage.status == SourceStatus.ERROR
        assert after_outage.error_message == "refused"
        assert not logic.has_ready_sources(self.team.id)

        claimed = logic.claim_refresh_source(source_id=source.id, team_id=self.team.id)
        logic.release_failed_source(
            source_id=source.id, team_id=self.team.id, claim_id=claimed.processing_claim_id, discard_documents=False
        )
        assert not logic.has_ready_sources(self.team.id)

        self.fake.error = None
        restored = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert restored is not None
        assert restored.status == SourceStatus.READY
        assert logic.has_ready_sources(self.team.id)

    def test_refresh_after_every_page_is_unshared_removes_the_stored_pages(self) -> None:
        self.fake.pages = [_page("p1", "Refund policy")]
        self.fake.bodies = {"p1": "Refunds take five days."}
        source = self._synced_source()

        self.fake.pages = []
        refreshed = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert refreshed is not None
        assert refreshed.status == SourceStatus.ERROR
        assert self._live_documents(source) == {}
        assert not KnowledgeChunk.objects.unscoped().filter(source=source).exists()

    def test_shared_page_that_falls_past_the_page_cap_keeps_its_document(self) -> None:
        self.fake.pages = [_page("a", "A"), _page("b", "B")]
        self.fake.bodies = {"a": "Text A.", "b": "Text B."}
        source = self._synced_source()
        KnowledgeSource.objects.unscoped().filter(id=source.id).update(crawl_config={"max_pages": 2})

        self.fake.fetched.clear()
        self.fake.pages = [_page("c", "C", edited=_NEW_EDIT), _page("a", "A"), _page("b", "B")]
        self.fake.bodies = {"c": "Text C."}
        logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert self.fake.fetched == ["c"]
        assert sorted(self._live_documents(source)) == ["a", "b", "c"]

    def test_first_sync_with_nothing_shared_ends_in_error(self) -> None:
        source = self._synced_source()

        assert source.status == SourceStatus.ERROR
        assert source.error_message == logic.NOTION_NO_PAGES_MESSAGE

    def test_token_row_cannot_be_deleted_while_its_source_uses_it(self) -> None:
        self.fake.pages = [_page("p1", "Refund policy")]
        self.fake.bodies = {"p1": "Refunds take five days."}
        source = self._synced_source()
        [row] = IntegrationManager.notion.token.list(self.team.id)

        with self.assertRaises(IntegrationInUse) as raised:
            IntegrationManager.notion.any.delete(self.team.id, row.id)

        assert [(usage.type, usage.id) for usage in raised.exception.usages] == [("knowledge_source", str(source.id))]
        assert IntegrationManager.notion.token.exists(self.team.id)

    def test_sync_after_the_token_row_is_deleted_ends_in_error(self) -> None:
        self.fake.pages = [_page("p1", "Refund policy")]
        self.fake.bodies = {"p1": "Refunds take five days."}
        source = self._synced_source()
        [row] = IntegrationManager.notion.token.list(self.team.id)
        IntegrationManager.notion.any.delete(self.team.id, row.id, ignore_usages=True)

        refreshed = logic.refresh_source(source_id=source.id, team_id=self.team.id)

        assert refreshed is not None
        assert refreshed.credentials_integration_id is None
        assert refreshed.last_refresh_status == RefreshStatus.ERROR
        assert refreshed.last_refresh_error == logic.NOTION_TOKEN_MISSING_MESSAGE
        assert self.fake.tokens == [_TOKEN, _TOKEN]

    def test_notion_sources_do_not_share_a_refresh_slot(self) -> None:
        for name in ("First", "Second"):
            self.fake.pages = [_page("p1", "Page")]
            self.fake.bodies = {"p1": "Text."}
            source = self._synced_source()
            KnowledgeSource.objects.unscoped().filter(id=source.id).update(refresh_interval="1h", name=name)
        self.traveller.shift(2 * 3600)

        slots = [slot for _team_id, _source_id, slot in logic.list_due_refresh_sources()]

        assert len(slots) == 2
        assert len(set(slots)) == 2


@patch("posthoganalytics.feature_enabled", return_value=True)
@patch("products.business_knowledge.backend.api.views.KnowledgeSourceViewSet._start_background_ingest")
class TestNotionSourceAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/business_knowledge/sources/"
        self.fake = _FakeNotionClient()
        self.enterContext(patch.object(logic.notion, "NotionClient", self.fake))

    def _create(self) -> Any:
        return self.client.post(
            self.url,
            {"source_type": "url", "crawl_mode": "notion", "name": "Wiki", "notion_token": f"  {_TOKEN} "},
            format="json",
        )

    def test_create_stores_the_token_and_never_returns_it(self, _start_ingest: Any, _ff: Any) -> None:
        response = self._create()

        assert response.status_code == 201, response.content
        assert response.json()["crawl_mode"] == "notion"
        assert response.json()["status"] == SourceStatus.PROCESSING
        assert _TOKEN not in response.content.decode()
        source = KnowledgeSource.objects.unscoped().get(id=response.json()["id"])
        [row] = IntegrationManager.notion.token.list(self.team.id)
        assert row.access_token == _TOKEN
        assert row.integration_id == str(source.id)
        assert row.display_name == "Acme"
        assert source.credentials_integration_id == row.reference

    def test_delete_removes_the_stored_token(self, _start_ingest: Any, _ff: Any) -> None:
        source_id = self._create().json()["id"]

        response = self.client.delete(f"{self.url}{source_id}/")

        assert response.status_code == 204, response.content
        assert not IntegrationManager.notion.any.exists(self.team.id)

    def test_create_with_a_token_notion_refuses_is_rejected(self, _start_ingest: Any, _ff: Any) -> None:
        self.fake.error = notion.NotionAuthError(notion.INVALID_TOKEN_MESSAGE)

        response = self._create()

        assert response.status_code == 400, response.content
        assert response.json()["attr"] == "notion_token"
        assert response.json()["detail"] == notion.INVALID_TOKEN_MESSAGE
        assert not KnowledgeSource.objects.unscoped().filter(team_id=self.team.id).exists()
        assert not IntegrationManager.notion.any.exists(self.team.id)

    def test_create_while_another_source_is_processing_does_not_call_notion(self, _start_ingest: Any, _ff: Any) -> None:
        assert self._create().status_code == 201

        response = self._create()

        assert response.status_code == 409, response.content
        assert len(self.fake.tokens) == 1

    def test_session_requests_to_create_a_notion_source_are_rate_limited(self, _start_ingest: Any, _ff: Any) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

        with patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True):
            statuses = [self._create().status_code for _ in range(11)]

        assert 429 not in statuses[:10]
        assert statuses[10] == 429
        assert len(self.fake.tokens) == 1

    def test_notion_source_cannot_be_turned_into_a_web_crawl(self, _start_ingest: Any, _ff: Any) -> None:
        source_id = self._create().json()["id"]

        response = self.client.patch(f"{self.url}{source_id}/", {"crawl_mode": "sitemap"}, format="json")

        assert response.status_code == 400, response.content
        assert KnowledgeSource.objects.unscoped().get(id=source_id).crawl_mode == "notion"


@patch("posthoganalytics.feature_enabled", return_value=True)
@patch("products.business_knowledge.backend.api.views.sync_connect", side_effect=Exception("temporal unavailable"))
class TestNotionSourceWithoutWorker(APIBaseTest):
    def test_create_does_not_sync_inside_the_request(self, _sync_connect: Any, _ff: Any) -> None:
        fake = _FakeNotionClient()
        fake.pages = [_page("p1", "Refund policy")]
        fake.bodies = {"p1": "Refunds take five days."}

        with patch.object(logic.notion, "NotionClient", fake):
            response = self.client.post(
                f"/api/projects/{self.team.id}/business_knowledge/sources/",
                {"source_type": "url", "crawl_mode": "notion", "name": "Wiki", "notion_token": _TOKEN},
                format="json",
            )

        assert response.status_code == 201, response.content
        assert response.json()["status"] == SourceStatus.ERROR
        assert fake.fetched == []
