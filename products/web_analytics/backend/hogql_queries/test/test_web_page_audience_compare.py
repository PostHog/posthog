from typing import Any, Optional

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)

from parameterized import parameterized

from posthog.schema import DateRange, WebAgentAnalyticsQuery, WebAgentAnalyticsQueryType

from products.web_analytics.backend.hogql_queries.bot_ua_fixtures import BOT_USER_AGENTS
from products.web_analytics.backend.hogql_queries.test.test_web_bots import _collapse_bot_tables
from products.web_analytics.backend.hogql_queries.web_agent_analytics import WebAgentAnalyticsQueryRunner

HUMAN_UA = BOT_USER_AGENTS["regular_browser"][0]
ASSISTANT_UA = BOT_USER_AGENTS["ai_assistant"][0]
CRAWLER_UA = BOT_USER_AGENTS["ai_crawler"][0]
HOST = "docs.example.com"


@snapshot_clickhouse_queries
class TestWebAgentAnalyticsPageAudience(ClickhouseTestMixin, APIBaseTest):
    def assertQueryMatchesSnapshot(
        self, query: str, params: Optional[dict[str, Any]] = None, replace_all_numbers: bool = False
    ) -> None:
        super().assertQueryMatchesSnapshot(_collapse_bot_tables(query), params, replace_all_numbers)

    def _event(
        self,
        event: str,
        distinct_id: str,
        user_agent: str,
        pathname: str,
        *,
        status_code: Optional[int] = None,
        timestamp: str = "2026-08-10T12:00:00Z",
    ) -> None:
        properties: dict[str, Any] = {"$host": HOST, "$pathname": pathname, "$raw_user_agent": user_agent}
        if status_code is not None:
            properties["proxy_status_code"] = status_code
        if event == "$pageview":
            properties["$session_id"] = f"session-{distinct_id}"
        _create_event(team=self.team, event=event, distinct_id=distinct_id, timestamp=timestamp, properties=properties)

    def _seed(self) -> None:
        for distinct_id in ("reader", "assistant", "crawler"):
            _create_person(team_id=self.team.pk, distinct_ids=[distinct_id], properties={})

        self._event("$pageview", "reader", HUMAN_UA, "/docs/start")
        self._event("$pageview", "reader", HUMAN_UA, "/docs/start", timestamp="2026-08-11T09:00:00Z")
        self._event("$http_log", "reader", HUMAN_UA, "/docs/start", status_code=200)
        self._event("$pageview", "reader", HUMAN_UA, "/pricing")
        self._event("$pageview", "reader", HUMAN_UA, "/docs/start", timestamp="2026-08-03T12:00:00Z")

        self._event("$http_log", "assistant", ASSISTANT_UA, "/docs/start", status_code=200)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/docs/start.md", status_code=404)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/docs/start/setup.md", status_code=404)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/docs/start/logo.svg", status_code=404)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/docs/starter.md", status_code=404)
        self._event("$http_log", "reader", HUMAN_UA, "/docs/start/setup.md", status_code=404)

        self._event("$http_log", "crawler", CRAWLER_UA, "/docs/start", status_code=200)

        self._event("$pageview", "reader", HUMAN_UA, "/retired", timestamp="2026-08-03T12:00:00Z")
        self._event(
            "$http_log", "assistant", ASSISTANT_UA, "/retired", status_code=200, timestamp="2026-08-03T12:00:00Z"
        )
        flush_persons_and_events()

    def _run(
        self,
        query_type: WebAgentAnalyticsQueryType = WebAgentAnalyticsQueryType.PAGE_AUDIENCE,
        *,
        page_keys: Optional[list[str]] = None,
        include_crawlers: bool = False,
    ) -> list[dict[str, Any]]:
        query = WebAgentAnalyticsQuery(
            queryType=query_type,
            dateRange=DateRange(date_from="2026-08-07", date_to="2026-08-13"),
            compareFilter={"compare": True},
            pageKeys=page_keys,
            includeCrawlers=include_crawlers,
            properties=[],
        )
        with time_machine.travel("2026-08-13T18:00:00Z", tick=False):
            response = WebAgentAnalyticsQueryRunner(team=self.team, query=query).calculate()
        assert response.columns is not None
        return [dict(zip(response.columns, row, strict=True)) for row in response.results]

    def test_pages_put_human_views_and_agent_requests_on_one_row(self) -> None:
        self._seed()

        rows = {row["page"]: row for row in self._run()}

        start = rows[f"{HOST}/docs/start"]
        self.assertEqual(
            {key: start[key] for key in start if key not in ("page", "agent_names")},
            {
                "human_visitors": 1,
                "human_views": 2,
                "agent_clients": 1,
                "agent_requests": 2,
                "agent_families": 1,
                "agent_md_requests": 1,
                "agent_not_found": 1,
                "agent_errors": 1,
                "human_visitors_prev": 1,
                "human_views_prev": 1,
                "agent_clients_prev": 0,
                "agent_requests_prev": 0,
            },
        )
        self.assertEqual(start["agent_names"], ["ChatGPT"])
        self.assertEqual(rows[f"{HOST}/pricing"]["human_views"], 1)
        self.assertEqual(rows[f"{HOST}/docs/starter"]["agent_not_found"], 1)
        self.assertNotIn(f"{HOST}/docs/start/logo.svg", rows)
        retired = rows[f"{HOST}/retired"]
        self.assertEqual(
            [retired[key] for key in ("human_views", "human_views_prev", "agent_requests", "agent_requests_prev")],
            [0, 1, 0, 1],
        )

    def test_crawlers_count_as_agents_only_when_included(self) -> None:
        self._seed()
        page_key = f"{HOST}/docs/start"

        default_rows = self._run(page_keys=[page_key])
        crawler_rows = self._run(page_keys=[page_key], include_crawlers=True)

        self.assertEqual([row["page"] for row in default_rows], [page_key])
        self.assertEqual((default_rows[0]["agent_clients"], default_rows[0]["agent_requests"]), (1, 2))
        self.assertEqual((crawler_rows[0]["agent_clients"], crawler_rows[0]["agent_requests"]), (2, 3))
        self.assertEqual(crawler_rows[0]["agent_families"], 2)

    def test_not_found_paths_cover_the_page_and_its_children(self) -> None:
        self._seed()

        rows = self._run(WebAgentAnalyticsQueryType.PAGE_NOT_FOUND_PATHS, page_keys=[f"{HOST}/docs/start"])

        self.assertEqual(
            [(row["path"], row["agent_not_found"], row["human_not_found"]) for row in rows],
            [("/docs/start.md", 1, 0), ("/docs/start/setup.md", 1, 1)],
        )

    @parameterized.expand([("trailing_slash", "/guides/intro/"), ("markdown_url", "/guides/intro.md")])
    def test_page_key_folds_in_its_md_twins(self, _name: str, page_path: str) -> None:
        for distinct_id in ("reader", "assistant"):
            _create_person(team_id=self.team.pk, distinct_ids=[distinct_id], properties={})
        self._event("$pageview", "reader", HUMAN_UA, "/guides/intro/")
        self._event("$http_log", "assistant", ASSISTANT_UA, "/guides/intro/", status_code=200)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/guides/intro.md", status_code=404)
        self._event("$http_log", "assistant", ASSISTANT_UA, "/guides/intro/index.md", status_code=200)
        flush_persons_and_events()
        page_key = f"{HOST}{page_path}"

        pages = self._run(page_keys=[page_key])
        not_found = self._run(WebAgentAnalyticsQueryType.PAGE_NOT_FOUND_PATHS, page_keys=[page_key])

        self.assertEqual(len(pages), 1)
        self.assertEqual(
            {key: pages[0][key] for key in ("human_views", "agent_requests", "agent_md_requests", "agent_not_found")},
            {"human_views": 1, "agent_requests": 3, "agent_md_requests": 2, "agent_not_found": 1},
        )
        self.assertEqual([row["path"] for row in not_found], ["/guides/intro.md"])
