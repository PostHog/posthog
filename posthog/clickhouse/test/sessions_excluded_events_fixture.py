from posthog.test.base import _create_event

from posthog.models.team import Team


def create_mcp_ai_and_web_events(
    team: Team, distinct_id: str, *, mcp_only_session_id: str, ai_only_session_id: str, web_session_id: str
) -> None:
    def create(event: str, session_id: str, timestamp: str, url: str | None = None) -> None:
        properties = {"$session_id": session_id}
        if url is not None:
            properties["$current_url"] = url
        _create_event(team=team, event=event, distinct_id=distinct_id, properties=properties, timestamp=timestamp)

    create("$mcp_tool_call", mcp_only_session_id, "2024-03-08T10:00:00")
    create("$ai_generation", ai_only_session_id, "2024-03-08T10:00:00")
    create("$ai_generation", web_session_id, "2024-03-08T09:00:00", url="https://example.com/ai-before")
    create("$pageview", web_session_id, "2024-03-08T10:00:00", url="https://example.com/entry")
    create("$pageview", web_session_id, "2024-03-08T10:05:00", url="https://example.com/exit")
    create("$ai_trace", web_session_id, "2024-03-08T11:00:00", url="https://example.com/ai-after")
