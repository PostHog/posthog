from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any, Optional, cast

import requests_mock as requests_mock_lib
from parameterized import parameterized

from products.warehouse_sources.sources.dovetail.dovetail import (
    DovetailResumeConfig,
    _format_incremental_value,
    dovetail_source,
    get_resource,
    validate_credentials,
)
from products.warehouse_sources.sources.dovetail.settings import DOVETAIL_BASE_URL
from products.warehouse_sources.sources.sdk import ResumableSourceManager, SourceResponse

BASE_URL = DOVETAIL_BASE_URL


class _FakeResumeManager(ResumableSourceManager[DovetailResumeConfig]):
    # In-memory stand-in — deliberately doesn't call super().__init__, so no Redis is touched.
    def __init__(self, state: Optional[dict[str, Any]] = None) -> None:
        self._state = state
        self.saved: list[dict[str, Any]] = []

    def can_resume(self) -> bool:
        return self._state is not None

    def load_state(self) -> Optional[DovetailResumeConfig]:
        return DovetailResumeConfig(paginator_state=self._state) if self._state is not None else None

    def save_state(self, data: DovetailResumeConfig) -> None:
        self.saved.append(data.paginator_state)


def _collect_rows(response: SourceResponse) -> list[dict[str, Any]]:
    items = response.items()
    assert isinstance(items, Iterable)
    pages = cast(list[list[dict[str, Any]]], list(items))
    return [row for page in pages for row in page]


class TestValidateCredentials:
    def test_valid_token(self, requests_mock: Any) -> None:
        requests_mock.get(f"{BASE_URL}/v1/token/info", json={"data": {"id": "tok1", "subdomain": "acme"}})

        result = validate_credentials("tok")

        assert result == (True, None)
        assert requests_mock.last_request.headers["Authorization"] == "Bearer tok"

    def test_network_failure(self, requests_mock: Any) -> None:
        import requests as requests_lib

        requests_mock.get(f"{BASE_URL}/v1/token/info", exc=requests_lib.exceptions.ConnectionError)

        result = validate_credentials("tok")

        assert result == (False, "Could not reach Dovetail. Please check your network and try again.")


class TestFormatIncrementalValue:
    @parameterized.expand(
        [
            ("naive_datetime", datetime(2024, 1, 1, 12, 0, 0), "2024-01-01T12:00:00+00:00"),
            ("aware_datetime", datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC), "2024-01-01T12:00:00+00:00"),
            ("date_only", date(2024, 1, 1), "2024-01-01T00:00:00+00:00"),
            ("string_passthrough", "2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z"),
        ]
    )
    def test_format(self, _name: str, value: Any, expected: str) -> None:
        assert _format_incremental_value(value) == expected


class TestGetResource:
    def test_full_refresh_endpoint_has_no_filter_param(self) -> None:
        resource = cast(
            dict[str, Any], get_resource("Projects", should_use_incremental_field=False, incremental_field=None)
        )

        assert resource["name"] == "Projects"
        assert resource["write_disposition"] == "replace"
        endpoint = resource["endpoint"]
        assert endpoint["path"] == "/v1/projects"
        assert endpoint["data_selector"] == "data"
        assert endpoint["params"] == {"page[limit]": 100, "sort": "created_at:asc"}
        assert endpoint["paginator"] == {
            "type": "cursor",
            "cursor_path": "page.next_cursor",
            "cursor_param": "page[start_cursor]",
        }
        assert resource["table_format"] == "delta"

    @parameterized.expand([("Tags",), ("Contacts",), ("Users",)])
    def test_other_full_refresh_endpoints_have_no_filter_param(self, endpoint_name: str) -> None:
        resource = cast(
            dict[str, Any], get_resource(endpoint_name, should_use_incremental_field=True, incremental_field=None)
        )
        # These endpoints have no incremental_fields declared, so requesting incremental sync
        # is a no-op: no filter param is added and the write disposition stays full replace.
        assert "filter[created_at][gte]" not in resource["endpoint"]["params"]
        assert resource["write_disposition"] == "replace"

    def test_incremental_endpoint_full_refresh_sends_null_filter(self) -> None:
        resource = cast(
            dict[str, Any], get_resource("Data", should_use_incremental_field=False, incremental_field=None)
        )

        assert resource["write_disposition"] == "replace"
        assert resource["endpoint"]["params"]["filter[created_at][gte]"] is None

    def test_incremental_endpoint_incremental_sends_incremental_param(self) -> None:
        resource = cast(dict[str, Any], get_resource("Data", should_use_incremental_field=True, incremental_field=None))

        assert resource["write_disposition"] == {"disposition": "merge", "strategy": "upsert"}
        param = resource["endpoint"]["params"]["filter[created_at][gte]"]
        assert param["type"] == "incremental"
        assert param["cursor_path"] == "created_at"
        assert param["convert"] is _format_incremental_value

    def test_highlights_defaults_to_created_at_when_no_field_chosen(self) -> None:
        resource = cast(
            dict[str, Any], get_resource("Highlights", should_use_incremental_field=True, incremental_field=None)
        )
        assert "filter[created_at][gte]" in resource["endpoint"]["params"]


class TestDovetailSourceTopLevel:
    def test_two_page_full_refresh_sync(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/projects",
            [
                {
                    "json": {
                        "data": [{"id": "p1", "title": "First"}],
                        "page": {"total_count": 2, "has_more": True, "next_cursor": "CURSOR1"},
                    }
                },
                {
                    "json": {
                        "data": [{"id": "p2", "title": "Second"}],
                        "page": {"total_count": 2, "has_more": False, "next_cursor": None},
                    }
                },
            ],
        )

        response = dovetail_source(
            api_key="tok",
            endpoint="Projects",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
        )
        rows = _collect_rows(response)

        assert rows == [{"id": "p1", "title": "First"}, {"id": "p2", "title": "Second"}]
        assert response.primary_keys == ["id"]
        assert response.sort_mode == "asc"
        assert response.partition_keys == ["created_at"]

        first_request, second_request = requests_mock.request_history
        assert first_request.qs["page[limit]"] == ["100"]
        assert "page[start_cursor]" not in first_request.qs
        # requests_mock's `.qs` lowercases query values.
        assert second_request.qs["page[start_cursor]"] == ["cursor1"]

    def test_incremental_sync_sends_filter(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/data",
            json={
                "data": [{"id": "d1", "created_at": "2024-01-02T00:00:00Z"}],
                "page": {"total_count": 1, "has_more": False, "next_cursor": None},
            },
        )

        response = dovetail_source(
            api_key="tok",
            endpoint="Data",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2024, 1, 1, tzinfo=UTC),
            incremental_field="created_at",
        )
        rows = _collect_rows(response)

        assert rows == [{"id": "d1", "created_at": "2024-01-02T00:00:00Z"}]
        request = requests_mock.request_history[0]
        assert request.qs["filter[created_at][gte]"] == ["2024-01-01t00:00:00+00:00"]

    def test_resumes_from_saved_cursor(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/data",
            json={
                "data": [{"id": "d2"}],
                "page": {"total_count": 1, "has_more": False, "next_cursor": None},
            },
        )
        manager = _FakeResumeManager(state={"cursor": "SAVED_CURSOR"})

        response = dovetail_source(
            api_key="tok",
            endpoint="Data",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=manager,
        )
        _collect_rows(response)

        request = requests_mock.request_history[0]
        assert request.qs["page[start_cursor]"] == ["saved_cursor"]

    def test_saves_checkpoint_after_batch(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/data",
            json={
                "data": [{"id": "d1"}],
                "page": {"total_count": 2, "has_more": True, "next_cursor": "NEXT"},
            },
        )
        manager = _FakeResumeManager()

        response = dovetail_source(
            api_key="tok",
            endpoint="Data",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=manager,
        )
        # The checkpoint for a page is only saved once the generator resumes past its `yield`
        # (see rest_client.paginate), so fetch the first page and then advance once more to
        # observe the checkpoint saved right after it.
        items = response.items()
        assert isinstance(items, Iterable)
        iterator = iter(items)
        next(iterator)
        next(iterator)

        assert manager.saved == [{"cursor": "NEXT"}]


class TestDovetailSourceFanout:
    def test_doc_comments_injects_parent_doc_id(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/docs",
            json={
                "data": [{"id": "doc1"}, {"id": "doc2"}],
                "page": {"total_count": 2, "has_more": False, "next_cursor": None},
            },
        )
        requests_mock.get(
            f"{BASE_URL}/v1/docs/doc1/comments",
            json={
                "data": [{"id": "c1", "body": "hello"}],
                "page": {"total_count": 1, "has_more": False, "next_cursor": None},
            },
        )
        requests_mock.get(
            f"{BASE_URL}/v1/docs/doc2/comments",
            json={
                "data": [{"id": "c2", "body": "world"}],
                "page": {"total_count": 1, "has_more": False, "next_cursor": None},
            },
        )

        response = dovetail_source(
            api_key="tok",
            endpoint="DocComments",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
        )
        rows = _collect_rows(response)

        assert rows == [
            {"id": "c1", "body": "hello", "doc_id": "doc1"},
            {"id": "c2", "body": "world", "doc_id": "doc2"},
        ]
        assert response.primary_keys == ["doc_id", "id"]

    def _mock_fields_fanout(self, requests_mock: Any) -> None:
        requests_mock.get(
            f"{BASE_URL}/v1/projects",
            json={
                "data": [{"id": "p1"}, {"id": "p2"}],
                "page": {"total_count": 2, "has_more": False, "next_cursor": None},
            },
        )

        def fields_response(request: Any, context: Any) -> dict[str, Any]:
            project_id = request.qs["filter[project_id]"][0]
            field_set_type = request.qs["filter[field_set_type]"][0]
            return {
                "data": [
                    {
                        "id": f"f-{project_id}-{field_set_type}",
                        "project_id": project_id,
                        "field_set_type": field_set_type,
                    }
                ],
                "page": {"total_count": 1, "has_more": False, "next_cursor": None},
            }

        requests_mock.get(f"{BASE_URL}/v1/fields", json=fields_response)

    def test_fields_fans_out_over_every_project_and_field_set_type(self, requests_mock: Any) -> None:
        self._mock_fields_fanout(requests_mock)

        response = dovetail_source(
            api_key="tok",
            endpoint="Fields",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
        )
        rows = _collect_rows(response)

        assert rows == [
            {"id": "f-p1-data", "project_id": "p1", "field_set_type": "data"},
            {"id": "f-p2-data", "project_id": "p2", "field_set_type": "data"},
            {"id": "f-p1-doc", "project_id": "p1", "field_set_type": "doc"},
            {"id": "f-p2-doc", "project_id": "p2", "field_set_type": "doc"},
        ]
        assert response.primary_keys == ["project_id", "id"]

        field_requests = [r for r in requests_mock.request_history if r.path == "/api/v1/fields"]
        assert [(r.qs["filter[project_id]"][0], r.qs["filter[field_set_type]"][0]) for r in field_requests] == [
            ("p1", "data"),
            ("p2", "data"),
            ("p1", "doc"),
            ("p2", "doc"),
        ]
        assert field_requests[0].qs["page[limit]"] == ["100"]

    def test_fields_multi_pass_fanout_saves_no_checkpoint(self, requests_mock: Any) -> None:
        self._mock_fields_fanout(requests_mock)
        manager = _FakeResumeManager()

        response = dovetail_source(
            api_key="tok",
            endpoint="Fields",
            team_id=1,
            job_id="job-1",
            resumable_source_manager=manager,
        )
        _collect_rows(response)

        # The manager holds one checkpoint and each pass paginates independently, so resuming
        # would restart in the wrong pass; the passes are cheap enough to redo instead.
        assert manager.saved == []

    @parameterized.expand(
        [
            ("channel_themes", "ChannelThemes", "channels", "themes", "channel_id", "created_at:asc"),
            ("channel_data", "ChannelData", "channels", "data", "channel_id", "source_timestamp:asc"),
            ("folder_contents", "FolderContents", "folders", "contents", "folder_id", "created_at:asc"),
        ]
    )
    def test_fanout_injects_parent_id_and_sends_child_sort(
        self,
        _name: str,
        endpoint: str,
        parent_segment: str,
        child_segment: str,
        parent_key: str,
        child_sort: str,
    ) -> None:
        with requests_mock_lib.Mocker() as mocker:
            self._run_fanout_case(mocker, endpoint, parent_segment, child_segment, parent_key, child_sort)

    def _run_fanout_case(
        self,
        mocker: Any,
        endpoint: str,
        parent_segment: str,
        child_segment: str,
        parent_key: str,
        child_sort: str,
    ) -> None:
        child_rows = {"p1": [{"id": "x1"}, {"id": "x2"}], "p2": [{"id": "x1"}]}
        mocker.get(
            f"{BASE_URL}/v1/{parent_segment}",
            json={
                "data": [{"id": "p1"}, {"id": "p2"}],
                "page": {"total_count": 2, "has_more": False, "next_cursor": None},
            },
        )
        for parent_id, rows in child_rows.items():
            mocker.get(
                f"{BASE_URL}/v1/{parent_segment}/{parent_id}/{child_segment}",
                [
                    {
                        "json": {
                            "data": rows[:1],
                            "page": {
                                "total_count": len(rows),
                                "has_more": len(rows) > 1,
                                "next_cursor": "NEXT" if len(rows) > 1 else None,
                            },
                        }
                    },
                    {
                        "json": {
                            "data": rows[1:],
                            "page": {"total_count": len(rows), "has_more": False, "next_cursor": None},
                        }
                    },
                ],
            )

        response = dovetail_source(
            api_key="tok",
            endpoint=endpoint,
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
        )
        rows = _collect_rows(response)

        # The same child id under two parents stays two rows, because the parent id is in the key.
        assert rows == [
            {"id": "x1", parent_key: "p1"},
            {"id": "x2", parent_key: "p1"},
            {"id": "x1", parent_key: "p2"},
        ]
        assert parent_key in (response.primary_keys or [])

        parent_request = mocker.request_history[0]
        assert parent_request.qs["sort"] == ["created_at:asc"]
        child_requests = mocker.request_history[1:]
        assert {r.qs["sort"][0] for r in child_requests} == {child_sort}
        assert [r.qs.get("page[start_cursor]") for r in child_requests] == [None, ["next"], None]

    @parameterized.expand([("channel_themes", "ChannelThemes", "themes"), ("channel_data", "ChannelData", "data")])
    def test_channel_fanout_skips_a_deleted_channel(self, _name: str, endpoint: str, child_segment: str) -> None:
        with requests_mock_lib.Mocker() as mocker:
            self._run_deleted_channel_case(mocker, endpoint, child_segment)

    def _run_deleted_channel_case(self, mocker: Any, endpoint: str, child_segment: str) -> None:
        mocker.get(
            f"{BASE_URL}/v1/channels",
            json={
                "data": [{"id": "gone", "deleted": True}, {"id": "ch1", "deleted": False}],
                "page": {"total_count": 2, "has_more": False, "next_cursor": None},
            },
        )
        mocker.get(
            f"{BASE_URL}/v1/channels/gone/{child_segment}", status_code=404, json={"errors": [{"title": "Not found"}]}
        )
        mocker.get(
            f"{BASE_URL}/v1/channels/ch1/{child_segment}",
            json={"data": [{"id": "x1"}], "page": {"total_count": 1, "has_more": False, "next_cursor": None}},
        )

        response = dovetail_source(
            api_key="tok",
            endpoint=endpoint,
            team_id=1,
            job_id="job-1",
            resumable_source_manager=_FakeResumeManager(),
        )

        assert _collect_rows(response) == [{"id": "x1", "channel_id": "ch1"}]
