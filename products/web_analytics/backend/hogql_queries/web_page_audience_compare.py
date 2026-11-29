import re
from typing import TYPE_CHECKING

from posthog.schema import WebAgentAnalyticsQueryType

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select

from products.web_analytics.backend.hogql_queries.agent_analytics_definitions import (
    AGENT_CATEGORIES,
    AGENT_CATEGORIES_WITH_CRAWLERS,
    AGENT_EVENTS,
    AGENT_HTTP_EVENT,
    AGENT_NAVIGATION_EVENTS,
    markdown_path_expr,
    response_status_code_expr,
    static_asset_expr,
)

if TYPE_CHECKING:
    from products.web_analytics.backend.hogql_queries.web_agent_analytics import WebAgentAnalyticsQueryRunner

PAGE_AUDIENCE_QUERY_TYPES = (WebAgentAnalyticsQueryType.PAGE_AUDIENCE, WebAgentAnalyticsQueryType.PAGE_NOT_FOUND_PATHS)
MAX_PAGE_KEYS = 100
MAX_AGENT_NAMES = 5
MARKDOWN_SUFFIX = re.compile(r"(?i)(/index)?\.md$")

# Humans are counted from client-side pageviews and agents from server requests, because
# agents almost never run the snippet and humans' $http_log rows would double-count them.
PAGES_QUERY = r"""
SELECT
    page,
    uniqIf(person_id, is_human AND {current_period}) AS human_visitors,
    countIf(is_human AND {current_period}) AS human_views,
    uniqIf(distinct_id, is_agent AND {current_period}) AS agent_clients,
    countIf(is_agent AND {current_period}) AS agent_requests,
    uniqIf(bot_name, is_agent AND bot_name != '' AND {current_period}) AS agent_families,
    arraySlice(arraySort(groupUniqArrayIf(bot_name, is_agent AND bot_name != '' AND {current_period})), 1, {max_agent_names}) AS agent_names,
    countIf(is_agent AND is_md AND {current_period}) AS agent_md_requests,
    countIf(is_agent AND status = 404 AND {current_period}) AS agent_not_found,
    countIf(is_agent AND status >= 400 AND {current_period}) AS agent_errors,
    uniqIf(person_id, is_human AND {previous_period}) AS human_visitors_prev,
    countIf(is_human AND {previous_period}) AS human_views_prev,
    uniqIf(distinct_id, is_agent AND {previous_period}) AS agent_clients_prev,
    countIf(is_agent AND {previous_period}) AS agent_requests_prev
FROM (
    SELECT
        {page_group} AS page,
        timestamp,
        person_id,
        distinct_id,
        `$virt_bot_name` AS bot_name,
        {status} AS status,
        {is_md} AS is_md,
        event IN {navigation_events} AND `$virt_traffic_type` = 'Regular' AS is_human,
        event = {http_event} AND `$virt_traffic_category` IN {agent_categories} AS is_agent
    FROM events
    WHERE and(
        event IN {events},
        {path_present},
        NOT ({static_asset}),
        {periods},
        {all_properties},
        {page_scope}
    )
)
WHERE is_human OR is_agent
GROUP BY page
HAVING human_views + agent_requests + human_views_prev + agent_requests_prev > 0
ORDER BY agent_requests DESC, human_views DESC, page ASC
"""

# The paths are kept raw: the point is to show the exact URL an agent guessed, such as a
# `.md` twin or a `/null` segment, so it can be redirected or published.
NOT_FOUND_QUERY = r"""
SELECT
    path,
    countIf(is_agent) AS agent_not_found,
    uniqIf(bot_name, is_agent AND bot_name != '') AS agent_families,
    arraySlice(arraySort(groupUniqArrayIf(bot_name, is_agent AND bot_name != '')), 1, {max_agent_names}) AS agent_names,
    countIf(is_human) AS human_not_found,
    maxIf(timestamp, is_agent) AS last_seen
FROM (
    SELECT
        {page_key} AS page,
        properties.$pathname AS path,
        timestamp,
        `$virt_bot_name` AS bot_name,
        `$virt_traffic_type` = 'Regular' AS is_human,
        `$virt_traffic_category` IN {agent_categories} AS is_agent
    FROM events
    WHERE and(
        event = {http_event},
        {status} = 404,
        {path_present},
        NOT ({static_asset}),
        {current_period},
        {all_properties},
        {page_tree_scope}
    )
)
WHERE is_human OR is_agent
GROUP BY path
HAVING agent_not_found > 0
ORDER BY agent_not_found DESC, path ASC
"""


class PageAudienceQueryBuilder:
    """Builds the `page_audience` and `page_not_found_paths` queries for the agent analytics runner."""

    def __init__(self, runner: "WebAgentAnalyticsQueryRunner") -> None:
        self.runner = runner
        self.query = runner.query

    def _page_keys(self) -> list[str] | None:
        if self.query.pageKeys is None:
            return None
        return list(dict.fromkeys(self.query.pageKeys))[:MAX_PAGE_KEYS]

    def _key_variants(self) -> dict[str, str]:
        # Trailing-slash sites publish the `.md` twin without the slash, so each requested key
        # also matches its slashed and unslashed spelling, and a key for the `.md` URL itself
        # matches the page it folds into. Expanding the constants keeps the per-row work to
        # the single regex in `_page_key`.
        variants: dict[str, str] = {}
        for key in self._page_keys() or []:
            base = MARKDOWN_SUFFIX.sub("", key).rstrip("/")
            for variant in (base, base + "/", key):
                variants.setdefault(variant, key)
        return variants

    def _page_key(self) -> ast.Expr:
        # The `.md` twin of a page lands on the page's own row, so an agent fetching
        # /docs/start.md or /docs/start/index.md and a person viewing /docs/start are
        # compared on one page.
        path = parse_expr(
            "replaceRegexpAll(properties.$pathname, {suffix}, '')",
            placeholders={"suffix": ast.Constant(value=MARKDOWN_SUFFIX.pattern)},
        )
        return ast.Call(
            name="concat",
            args=[
                ast.Call(name="coalesce", args=[ast.Field(chain=["properties", "$host"]), ast.Constant(value="")]),
                self.runner._apply_path_cleaning(path),
            ],
        )

    def _page_group(self) -> ast.Expr:
        if self.query.pageKeys is None:
            return self._page_key()
        variants = self._key_variants()
        return ast.Call(
            name="transform",
            args=[
                self._page_key(),
                ast.Array(exprs=[ast.Constant(value=variant) for variant in variants]),
                ast.Array(exprs=[ast.Constant(value=key) for key in variants.values()]),
                self._page_key(),
            ],
        )

    def _page_scope(self) -> ast.Expr:
        if self.query.pageKeys is None:
            return ast.Constant(value=True)
        return ast.CompareOperation(
            op=ast.CompareOperationOp.In,
            left=self._page_key(),
            right=ast.Tuple(
                exprs=[ast.Constant(value=key) for key in self._key_variants()] or [ast.Constant(value="")]
            ),
        )

    def _page_tree_scope(self) -> ast.Expr:
        page_keys = self._page_keys()
        if page_keys is None:
            return ast.Constant(value=True)
        if not page_keys:
            return ast.Constant(value=False)
        prefixes = dict.fromkeys(MARKDOWN_SUFFIX.sub("", key).rstrip("/") + "/" for key in page_keys)
        return ast.Or(
            exprs=[
                self._page_scope(),
                *(
                    parse_expr(
                        "startsWith({page}, {prefix})",
                        placeholders={"page": self._page_key(), "prefix": ast.Constant(value=prefix)},
                    )
                    for prefix in prefixes
                ),
            ]
        )

    def _agent_categories(self) -> ast.Tuple:
        categories = AGENT_CATEGORIES_WITH_CRAWLERS if self.query.includeCrawlers else AGENT_CATEGORIES
        return ast.Tuple(exprs=[ast.Constant(value=category) for category in categories])

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            "events": ast.Tuple(exprs=[ast.Constant(value=event) for event in AGENT_EVENTS]),
            "navigation_events": ast.Tuple(exprs=[ast.Constant(value=event) for event in AGENT_NAVIGATION_EVENTS]),
            "http_event": ast.Constant(value=AGENT_HTTP_EVENT),
            "agent_categories": self._agent_categories(),
            "page_key": self._page_key(),
            "page_group": self._page_group(),
            "page_scope": self._page_scope(),
            "page_tree_scope": self._page_tree_scope(),
            "path_present": parse_expr("isNotNull(properties.$pathname) AND properties.$pathname != ''"),
            "static_asset": static_asset_expr(),
            "status": response_status_code_expr(),
            "is_md": markdown_path_expr(),
            "current_period": self.runner._current_period_expression("timestamp"),
            "previous_period": self.runner._previous_period_expression("timestamp"),
            "periods": self.runner._periods_expression("timestamp"),
            "all_properties": self.runner.all_properties(),
            "max_agent_names": ast.Constant(value=MAX_AGENT_NAMES),
        }

    def to_query(self) -> ast.SelectQuery:
        template = (
            NOT_FOUND_QUERY if self.query.queryType == WebAgentAnalyticsQueryType.PAGE_NOT_FOUND_PATHS else PAGES_QUERY
        )
        query = parse_select(template, timings=self.runner.timings, placeholders=self._placeholders())
        assert isinstance(query, ast.SelectQuery)
        return query
