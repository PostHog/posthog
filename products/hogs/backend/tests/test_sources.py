import json

from django.test import SimpleTestCase

from parameterized import parameterized

from products.hogs.backend.sources import _search_tool, server_items
from products.mcp_store.backend.facade.contracts import ConnectorCallOutcome, ConnectorTool


def tool(name: str, properties: list[str], required: list[str] | None = None) -> ConnectorTool:
    schema = {"properties": {p: {"type": "string"} for p in properties}, "required": required or []}
    return ConnectorTool(name=name, description="", input_schema=schema, read_only=False)


class TestServerSources(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "preferred tool wins",
                "mcp.linear.app",
                [tool("search_documentation", ["query"]), tool("list_issues", ["query"])],
                "list_issues",
                "query",
            ),
            (
                "other required input is skipped",
                "",
                [tool("search_jql", ["query", "jql"], ["jql"]), tool("find_pages", ["q"])],
                "find_pages",
                "q",
            ),
            ("no search verb", "", [tool("get_page", ["query"])], None, None),
        ]
    )
    def test_picks_the_search_tool(
        self, _: str, host: str, tools: list[ConnectorTool], name: str | None, argument: str | None
    ) -> None:
        chosen = _search_tool(tools, host)
        assert (chosen.name if chosen else None) == name
        assert (chosen.argument if chosen else None) == argument

    @parameterized.expand(
        [
            ("structured", {"results": [{"title": "Triggers", "contentUrl": "https://x.example.com/a#part"}]}, None),
            (
                "json text",
                None,
                {"data": {"pages": [{"id": "p1", "name": "Runbook", "object": "page"}, {"id": "p1", "name": "Again"}]}},
            ),
        ]
    )
    def test_reads_items_from_any_result_shape(self, _: str, structured: object, text: object) -> None:
        content = ({"type": "text", "text": json.dumps(text)},) if text is not None else ()
        outcome = ConnectorCallOutcome(status="ok", content=content, structured_content=structured)
        items = server_items(outcome, "app")
        assert [(i.key, i.label, i.kind) for i in items] == (
            [("https://x.example.com/a", "Triggers", "page")] if structured else [("p1", "Runbook", "page")]
        )
