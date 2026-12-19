from typing import Any

import pytest

from products.warehouse_sources.sources.manus._config import ManusSourceConfig
from products.warehouse_sources.sources.manus.manus import validate_credentials
from products.warehouse_sources.sources.manus.source import ManusSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(ManusSource(), ManusSourceConfig(api_key="manus_test_key"))


def _page(rows: list[dict[str, Any]], next_cursor: str | None = None) -> ScriptedResponse:
    body: dict[str, Any] = {"ok": True, "request_id": "r", "data": rows, "has_more": next_cursor is not None}
    if next_cursor is not None:
        body["next_cursor"] = next_cursor
    return ScriptedResponse(json=body)


def _error(status: int, code: str) -> ScriptedResponse:
    return ScriptedResponse(
        status=status, json={"ok": False, "request_id": "r", "error": {"code": code, "message": code}}
    )


class TestManusLists:
    def test_tasks_walk_next_cursor_oldest_first_until_it_is_gone(self) -> None:
        result = _driver().run(
            "tasks",
            [
                _page([{"id": "t1", "created_at": 1767225600}], "c2"),
                _page([{"id": "t2", "created_at": 1767312000}], "c3"),
                _page([{"id": "t3", "created_at": 1767398400}]),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/v2/task.list"] * 3
        assert result.params("cursor") == [None, "c2", "c3"]
        assert result.params("limit") == ["100"] * 3
        assert result.params("order") == ["asc"] * 3
        assert [row["id"] for row in result.rows] == ["t1", "t2", "t3"]
        assert result.requests[0].headers["x-manus-api-key"] == "manus_test_key"

    def test_project_files_fan_out_over_projects_and_carry_the_project_id(self) -> None:
        result = _driver().run(
            "project_files",
            [
                _page([{"id": "p1", "name": "One"}, {"id": "p2", "name": "Two"}]),
                _page([{"id": "f1", "filename": "a.pdf", "created_at": "1767225600"}], "fc2"),
                _page([{"id": "f2", "filename": "b.pdf", "created_at": "1767312000"}]),
                # Manus leaves out `data` for a project with no files.
                ScriptedResponse(json={"ok": True, "request_id": "r", "has_more": False}),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/v2/project.list"] + ["/v2/project.listFiles"] * 3
        assert result.params("project_id") == [None, "p1", "p1", "p2"]
        assert result.params("cursor") == [None, None, "fc2", None]
        assert result.params("limit") == [None, "200", "200", "200"]
        assert [(row["project_id"], row["id"]) for row in result.rows] == [("p1", "f1"), ("p1", "f2")]

    @pytest.mark.parametrize("status,code", [(401, "unauthenticated"), (403, "permission_denied")])
    def test_auth_errors_match_a_non_retryable_message(self, status: int, code: str) -> None:
        result = _driver().run("artifacts", [_error(status, code)])

        assert result.raised is not None
        error_text = str(result.raised)
        assert any(key in error_text for key in ManusSource().get_non_retryable_errors())


class TestManusValidateCredentials:
    @pytest.mark.parametrize(
        "answer,expected",
        [
            (
                ScriptedResponse(json={"ok": True, "request_id": "r", "message": "ok", "user_id": "u1"}),
                (True, None),
            ),
            (
                _error(401, "unauthenticated"),
                (False, "Manus didn't accept this API key. Create a new key in the Developers settings of Manus."),
            ),
            (
                _error(503, "unavailable"),
                (False, "The Manus API returned an unexpected status code (503). Try again in a few minutes."),
            ),
        ],
    )
    def test_maps_the_user_me_response_to_a_message(
        self, answer: ScriptedResponse, expected: tuple[bool, str | None]
    ) -> None:
        # The tracked session retries a 5xx, so a server error answers every attempt.
        with scripted_network(always(answer) if answer.status >= 500 else [answer]) as network:
            assert validate_credentials("manus_test_key", "v2") == expected

        request = network.requests_log[0]
        assert request.url == "https://api.manus.ai/v2/user.me"
        assert request.headers["x-manus-api-key"] == "manus_test_key"
