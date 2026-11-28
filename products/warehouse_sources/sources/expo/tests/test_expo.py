from typing import Any

import pytest
import time_machine
from unittest import mock

import requests

from products.warehouse_sources.sources.expo.expo import (
    PAGE_SIZE,
    ExpoAPIError,
    ExpoResumeConfig,
    get_rows,
    validate_credentials,
)

_MODULE = "products.warehouse_sources.sources.expo.expo"


def _manager(resume_state: ExpoResumeConfig | None = None) -> mock.MagicMock:
    manager = mock.MagicMock()
    manager.can_resume.return_value = resume_state is not None
    manager.load_state.return_value = resume_state
    return manager


def _response(payload: dict[str, Any], status_code: int = 200) -> mock.MagicMock:
    response = mock.MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status_code}", response=response)
    return response


def _rows(collection: str, count: int) -> dict[str, Any]:
    return {"data": {"app": {"byId": {"id": "app", collection: [{"id": str(i)} for i in range(count)]}}}}


def _connection(path: tuple[str, ...], ids: list[str], end_cursor: str | None) -> dict[str, Any]:
    node: dict[str, Any] = {
        "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
        "edges": [{"cursor": f"cur-{i}", "node": {"id": i}} for i in ids],
    }
    for field in reversed(path):
        node = {field: node}
    return {"data": {"app": {"byId": {"id": "app", **node}}}}


_NOW = "2026-06-15T12:00:00Z"


class TestExpoTransport:
    def test_a_full_page_advances_the_offset(self) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [_response(_rows("builds", PAGE_SIZE)), _response(_rows("builds", 1))]
        manager = _manager()

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            list(get_rows("token", "app", "builds", mock.MagicMock(), manager))

        assert session.post.call_args_list[1].kwargs["json"]["variables"]["offset"] == PAGE_SIZE
        assert manager.save_state.call_args_list == [mock.call(ExpoResumeConfig(offset=PAGE_SIZE))]

    def test_it_resumes_from_the_saved_offset(self) -> None:
        session = mock.MagicMock()
        session.post.return_value = _response(_rows("builds", 1))

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            list(get_rows("token", "app", "builds", mock.MagicMock(), _manager(ExpoResumeConfig(offset=300))))

        assert session.post.call_args.kwargs["json"]["variables"]["offset"] == 300

    def test_a_graphql_error_in_a_200_response_stops_the_sync(self) -> None:
        # GraphQL reports authorization and validation failures in the body of a 200, so a source
        # that only checks the status code would sync an empty table and call it success.
        session = mock.MagicMock()
        session.post.return_value = _response({"errors": [{"message": "Entity not authorized"}]})

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            with pytest.raises(ExpoAPIError, match="Entity not authorized"):
                list(get_rows("token", "app", "builds", mock.MagicMock(), _manager()))

    def test_a_missing_project_stops_the_sync(self) -> None:
        session = mock.MagicMock()
        session.post.return_value = _response({"data": {"app": {"byId": None}}})

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            with pytest.raises(ExpoAPIError, match="project not found"):
                list(get_rows("token", "app", "builds", mock.MagicMock(), _manager()))


class TestExpoCursorCollections:
    @pytest.mark.parametrize(
        "endpoint, path, windowed",
        [
            ("updates", ("updatesPaginated",), False),
            ("workflow_runs", ("workflowRunsPaginated",), False),
            ("observe_errors", ("observe", "errors", "occurrences"), True),
            ("observe_update_downloads", ("observe", "easUpdates", "list"), True),
        ],
    )
    def test_it_walks_the_connection_to_the_last_page(
        self, endpoint: str, path: tuple[str, ...], windowed: bool
    ) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [
            _response(_connection(path, ["a", "b"], "c1")),
            _response(_connection(path, ["c"], None)),
        ]
        manager = _manager()

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            pages = list(get_rows("token", "app", endpoint, mock.MagicMock(), manager))

        assert pages == [[{"id": "a"}, {"id": "b"}], [{"id": "c"}]]
        first, second = (call.kwargs["json"]["variables"] for call in session.post.call_args_list)
        assert first["after"] is None and second["after"] == "c1"
        assert ("startTime" in first) is windowed
        saved = manager.save_state.call_args_list
        assert len(saved) == 1 and saved[0].args[0].after == "c1"
        # The cursor is only valid for the window it was read with, so the window is saved with it.
        assert (saved[0].args[0].start_time == first.get("startTime")) and (
            saved[0].args[0].end_time == first.get("endTime")
        )

    @pytest.mark.parametrize(
        "should_use_incremental_field, last_value, expected_start",
        [
            (False, None, "2026-03-17T12:00:00.000Z"),
            (True, "2026-06-13T08:30:00Z", "2026-06-13T08:30:00.000Z"),
            # Observe keeps 90 days of data, so an older cursor starts at the retention limit.
            (True, "2025-01-01T00:00:00Z", "2026-03-17T12:00:00.000Z"),
        ],
        ids=["full_refresh", "incremental", "cursor_older_than_retention"],
    )
    def test_observe_errors_read_ascending_from_the_incremental_start(
        self, should_use_incremental_field: bool, last_value: str | None, expected_start: str
    ) -> None:
        session = mock.MagicMock()
        session.post.return_value = _response(_connection(("observe", "errors", "occurrences"), ["a"], None))

        with time_machine.travel(_NOW, tick=False), mock.patch(f"{_MODULE}._get_session", return_value=session):
            list(
                get_rows(
                    "token",
                    "app",
                    "observe_errors",
                    mock.MagicMock(),
                    _manager(),
                    should_use_incremental_field=should_use_incremental_field,
                    db_incremental_field_last_value=last_value,
                )
            )

        request = session.post.call_args.kwargs["json"]
        assert request["variables"]["startTime"] == expected_start
        assert request["variables"]["endTime"] == "2026-06-15T12:00:00.000Z"
        # `sort_mode="asc"` relies on this sort; without it a resumed run would skip rows.
        assert "orderBy: {field: TIMESTAMP, direction: ASC}" in request["query"]

    def test_it_resumes_from_the_saved_cursor_and_window(self) -> None:
        session = mock.MagicMock()
        session.post.return_value = _response(_connection(("observe", "errors", "occurrences"), ["a"], None))
        saved = ExpoResumeConfig(after="c9", start_time="2026-06-01T00:00:00.000Z", end_time="2026-06-02T00:00:00.000Z")

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            list(get_rows("token", "app", "observe_errors", mock.MagicMock(), _manager(saved)))

        variables = session.post.call_args.kwargs["json"]["variables"]
        assert (variables["after"], variables["startTime"], variables["endTime"]) == (
            "c9",
            "2026-06-01T00:00:00.000Z",
            "2026-06-02T00:00:00.000Z",
        )


class TestExpoCredentials:
    def test_a_valid_token_with_project_access_passes(self) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [
            _response({"data": {"meActor": {"id": "r1"}}}),
            _response(_rows("builds", 1)),
        ]

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            assert validate_credentials("token", "app") == (True, None)

        # Expo gives robot and SSO user tokens no `viewer`, so the probe must ask for `meActor`.
        assert "meActor" in session.post.call_args_list[0].kwargs["json"]["query"]

    @pytest.mark.parametrize(
        "actor_response, expected",
        [
            ({"errors": [{"message": "Token has been revoked."}]}, "(Token has been revoked)"),
            ({"errors": [{"message": "Unknown token tok_secret_123"}]}, "(Unknown token REDACTED)"),
            ({"data": {"meActor": None}}, "did not return an account"),
        ],
    )
    def test_a_rejected_token_is_reported(self, actor_response: dict[str, Any], expected: str) -> None:
        session = mock.MagicMock()
        session.post.return_value = _response(actor_response)

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            valid, message = validate_credentials("tok_secret_123", "app")

        assert valid is False
        assert message is not None and "access token" in message and expected in message

    @pytest.mark.parametrize(
        "project_response",
        [
            {"errors": [{"message": "Entity not authorized"}]},
            {"data": {"app": {"byId": None}}},
        ],
    )
    def test_a_valid_token_without_project_access_names_the_project(self, project_response: dict[str, Any]) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [
            _response({"data": {"meActor": {"id": "u1"}}}),
            _response(project_response),
        ]

        with mock.patch(f"{_MODULE}._get_session", return_value=session):
            valid, message = validate_credentials("token", "app")

        assert valid is False
        assert message is not None and "project ID" in message
