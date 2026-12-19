from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from unittest import mock

import requests

from products.warehouse_sources.sources.pocketbase._config import PocketBaseSourceConfig
from products.warehouse_sources.sources.pocketbase.pocketbase import (
    PocketBaseAuthError,
    PocketBaseConfigError,
    PocketBaseRequestError,
    PocketBaseResumeConfig,
    resolve_instance_url,
)
from products.warehouse_sources.sources.pocketbase.source import (
    INVALID_TOKEN_MESSAGE,
    NOT_SUPERUSER_MESSAGE,
    REDIRECT_MESSAGE,
    UNREACHABLE_MESSAGE,
    PocketBaseSource,
)
from products.warehouse_sources.sources.sdk import UNRESOLVED_HOST_REASON, TemporaryHostResolutionError
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)

MODULE = "products.warehouse_sources.sources.pocketbase.pocketbase"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.fake-superuser-token"
CONFIG = PocketBaseSourceConfig(instance_url="https://pb.example.com", auth_token=TOKEN)

# Error bodies in the shape PocketBase's API docs give for each status.
UNAUTHORIZED_BODY = {"status": 401, "message": "The request requires valid record authorization token.", "data": {}}
FORBIDDEN_BODY = {"status": 403, "message": "Only superusers can perform this action.", "data": {}}
BAD_FILTER_BODY = {
    "status": 400,
    "message": "Something went wrong while processing your request. Invalid filter.",
    "data": {},
}


@pytest.fixture(autouse=True)
def _allow_test_host() -> Iterator[None]:
    # `is_url_allowed` resolves DNS outside dev mode; the hosts here are fake.
    with mock.patch(f"{MODULE}.is_url_allowed", return_value=(True, None)):
        yield


def _field(name: str, type_: str, **options: Any) -> dict[str, Any]:
    return {"id": f"{type_}{name}", "name": name, "type": type_, "system": False, "hidden": False, **options}


ID = _field("id", "text", system=True, primaryKey=True, required=True)
CREATED = _field("created", "autodate", onCreate=True, onUpdate=False)
UPDATED = _field("updated", "autodate", onCreate=True, onUpdate=True)

POSTS = {
    "id": "_pbc_1",
    "name": "posts",
    "type": "base",
    "system": False,
    "fields": [
        ID,
        _field("title", "text", required=True),
        _field("published_on", "date"),
        _field("meta", "json"),
        _field("internal_note", "text", hidden=True),
        CREATED,
        UPDATED,
    ],
}
USERS = {
    "id": "_pb_users_auth_",
    "name": "users",
    "type": "auth",
    "system": False,
    "fields": [
        ID,
        _field("password", "password", hidden=True, required=True),
        _field("tokenKey", "text", hidden=True, required=True),
        _field("email", "email", required=True),
        _field("verified", "bool"),
        CREATED,
        UPDATED,
    ],
}
NOTES = {"id": "_pbc_2", "name": "notes", "type": "base", "system": False, "fields": [ID, _field("body", "editor")]}
STATS = {"id": "_pbc_3", "name": "post_stats", "type": "view", "system": False, "fields": [ID, _field("n", "number")]}
SUPERUSERS = {**USERS, "id": "_pbc_4", "name": "_superusers", "system": True}


def _page(items: list[dict[str, Any]], per_page: int = 2) -> ScriptedResponse:
    return ScriptedResponse(json={"page": 1, "perPage": per_page, "totalItems": -1, "totalPages": -1, "items": items})


def _post(record_id: str, updated: str = "2024-05-01 10:00:00.000Z") -> dict[str, Any]:
    return {
        "id": record_id,
        "title": f"Post {record_id}",
        "published_on": "",
        "meta": None,
        "created": "2024-01-01 09:00:00.000Z",
        "updated": updated,
    }


class FakePocketBase:
    """Answers the collection lookup, then each records request from a queue of pages."""

    def __init__(self, pages: list[ScriptedResponse], collection: dict[str, Any] | None = None) -> None:
        self.collection = collection or POSTS
        self.pages = list(pages)

    def __call__(self, request: RecordedRequest) -> ScriptedResponse:
        if request.path == f"/api/collections/{self.collection['name']}":
            return ScriptedResponse(json=self.collection)
        assert request.path == f"/api/collections/{self.collection['name']}/records", request.path
        return self.pages.pop(0)


def _driver() -> SourceDriver:
    return SourceDriver(PocketBaseSource(), CONFIG)


def _records_requests(result: Any) -> list[RecordedRequest]:
    return [request for request in result.requests if request.path.endswith("/records")]


def test_get_schemas_lists_base_and_auth_collections_across_pages() -> None:
    pages = [_page([POSTS, USERS]), _page([STATS, SUPERUSERS]), _page([NOTES])]
    with scripted_network(pages) as network:
        schemas = {schema.name: schema for schema in PocketBaseSource().get_schemas(CONFIG, team_id=1)}

    assert [request.param("page") for request in network.requests_log] == ["1", "2", "3"]
    assert {request.headers["authorization"] for request in network.requests_log} == {TOKEN}
    assert set(schemas) == {"posts", "users", "notes"}
    assert {field["field"] for field in schemas["users"].incremental_fields} == {"created", "updated"}
    assert [column[0] for column in schemas["users"].columns] == ["id", "email", "verified", "created", "updated"]
    assert schemas["notes"].supports_incremental is False
    assert schemas["notes"].incremental_fields == []
    assert all(schema.supports_append is False for schema in schemas.values())


def test_full_refresh_walks_id_keyset_pages_and_stops_on_a_short_page() -> None:
    fake = FakePocketBase([_page([_post("a1"), _post("b2")]), _page([_post("c3")])])

    result = _driver().run("posts", fake, should_use_incremental_field=False)

    assert result.raised is None
    records = _records_requests(result)
    assert [request.param("filter") for request in records] == [None, "(id > 'b2')"]
    assert {request.param("sort") for request in records} == {"id"}
    assert {request.param("skipTotal") for request in records} == {"1"}
    # Hidden fields never leave the server.
    assert {request.param("fields") for request in records} == {"id,title,published_on,meta,created,updated"}
    assert [row["id"] for row in result.rows] == ["a1", "b2", "c3"]
    assert result.committed_states[-1] == PocketBaseResumeConfig(keys=["id"], last_values=["c3"])
    assert result.response is not None
    assert result.response.sort_mode is None
    assert result.response.partition_keys == ["created"]


def test_a_full_page_is_followed_until_an_empty_page() -> None:
    fake = FakePocketBase([_page([_post("a1"), _post("b2")]), _page([])])

    result = _driver().run("posts", fake, should_use_incremental_field=False)

    assert result.raised is None
    assert len(_records_requests(result)) == 2
    assert [row["id"] for row in result.rows] == ["a1", "b2"]


@pytest.mark.parametrize(
    ("watermark", "expected_base"),
    [
        (None, "(updated != '')"),
        (
            datetime(2024, 5, 1, 10, 0, 0, 123456, tzinfo=UTC),
            "(updated != '') && (updated >= '2024-05-01 10:00:00.123Z')",
        ),
        ("2024-05-01T12:00:00+02:00", "(updated != '') && (updated >= '2024-05-01 10:00:00.000Z')"),
    ],
)
def test_incremental_read_filters_on_the_watermark_and_sorts_by_the_field(watermark: Any, expected_base: str) -> None:
    fake = FakePocketBase(
        [
            _page([_post("z9", "2024-05-01 10:00:00.200Z"), _post("a1", "2024-05-01 10:00:00.300Z")]),
            _page([_post("b2", "2024-05-01 10:00:00.300Z")]),
        ]
    )

    result = _driver().run("posts", fake, incremental_field="updated", db_incremental_field_last_value=watermark)

    assert result.raised is None
    records = _records_requests(result)
    assert {request.param("sort") for request in records} == {"updated,id"}
    assert [request.param("filter") for request in records] == [
        expected_base,
        f"{expected_base} && (updated >= '2024-05-01 10:00:00.300Z' && (updated > '2024-05-01 10:00:00.300Z' "
        "|| (updated = '2024-05-01 10:00:00.300Z' && id > 'a1')))",
    ]
    assert result.response is not None
    assert result.response.sort_mode == "asc"


def test_rows_parse_dates_and_keep_json_fields_as_text() -> None:
    record = {
        "id": "a1",
        "title": "Hello",
        "published_on": "2024-03-02 00:00:00.000Z",
        "meta": {"tags": ["x"]},
        "created": "",
        "updated": "2024-05-01 10:00:00.123Z",
    }
    fake = FakePocketBase([_page([record, {**_post("b2"), "meta": 7}], per_page=500)])

    result = _driver().run("posts", fake, should_use_incremental_field=False)

    first, second = result.rows
    assert first["published_on"] == datetime(2024, 3, 2, tzinfo=UTC)
    assert first["created"] is None
    assert first["updated"] == datetime(2024, 5, 1, 10, 0, 0, 123000, tzinfo=UTC)
    assert first["meta"] == '{"tags": ["x"]}'
    assert second["meta"] == "7"
    assert second["published_on"] is None


@pytest.mark.parametrize(
    ("resume_state", "expected_first_filter"),
    [
        (PocketBaseResumeConfig(keys=["id"], last_values=["it's\\x"]), "(id > 'it\\'s\\\\x')"),
        # A cursor from an incremental run does not apply to a full refresh.
        (PocketBaseResumeConfig(keys=["updated", "id"], last_values=["2024-01-01 00:00:00.000Z", "a1"]), None),
    ],
)
def test_resume_continues_from_a_matching_cursor_only(
    resume_state: PocketBaseResumeConfig, expected_first_filter: str | None
) -> None:
    fake = FakePocketBase([_page([_post("zz")])])

    result = _driver().run("posts", fake, should_use_incremental_field=False, resume_state=resume_state)

    assert result.raised is None
    assert _records_requests(result)[0].param("filter") == expected_first_filter


@pytest.mark.parametrize(
    ("respond", "incremental_field", "expected_error", "expected_message"),
    [
        (
            always(ScriptedResponse(status=401, json=UNAUTHORIZED_BODY)),
            None,
            PocketBaseAuthError,
            "PocketBase rejected the auth token: The request requires valid record authorization token.",
        ),
        (
            always(ScriptedResponse(status=403, json=FORBIDDEN_BODY)),
            None,
            PocketBaseAuthError,
            "PocketBase allows this request only for superusers",
        ),
        (
            always(ScriptedResponse(status=404, json={"status": 404, "message": "Missing collection context."})),
            None,
            PocketBaseRequestError,
            "PocketBase answered 404 for https://pb.example.com/api/collections/posts",
        ),
        (
            always(ScriptedResponse(status=302, headers={"Location": "https://elsewhere.example.com/"})),
            None,
            PocketBaseRequestError,
            "PocketBase answered with a redirect (302)",
        ),
        (
            FakePocketBase([ScriptedResponse(status=400, json=BAD_FILTER_BODY)]),
            None,
            PocketBaseRequestError,
            "PocketBase rejected the request: Something went wrong while processing your request. Invalid filter.",
        ),
        (
            FakePocketBase([_page([_post("a1"), _post("b2")]), _page([_post("a1"), _post("b2")])]),
            None,
            PocketBaseRequestError,
            "same page of posts twice",
        ),
        (
            FakePocketBase([ScriptedResponse(body=b"<html>proxy</html>")]),
            None,
            PocketBaseRequestError,
            "did not answer with JSON",
        ),
        (FakePocketBase([]), "published_on", PocketBaseConfigError, "can't sync this collection incrementally"),
    ],
)
def test_extraction_errors(
    respond: Any, incremental_field: str | None, expected_error: type[Exception], expected_message: str
) -> None:
    result = _driver().run("posts", respond, incremental_field=incremental_field)

    assert isinstance(result.raised, expected_error)
    assert expected_message in str(result.raised)
    assert TOKEN not in str(result.raised)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (ScriptedResponse(json={"page": 1, "perPage": 1, "items": []}), (True, None)),
        (ScriptedResponse(status=401, json=UNAUTHORIZED_BODY), (False, INVALID_TOKEN_MESSAGE)),
        (ScriptedResponse(status=403, json=FORBIDDEN_BODY), (False, NOT_SUPERUSER_MESSAGE)),
        (ScriptedResponse(status=301, headers={"Location": "https://pb.example.com/x"}), (False, REDIRECT_MESSAGE)),
        (requests.ConnectionError("refused"), (False, UNREACHABLE_MESSAGE)),
    ],
)
def test_validate_credentials(answer: Any, expected: tuple[bool, str | None]) -> None:
    with scripted_network(always(answer)) as network:
        result = PocketBaseSource().validate_credentials(CONFIG, team_id=1)

    assert result == expected
    assert network.requests_log[0].path == "/api/collections"
    assert network.requests_log[0].headers["authorization"] == TOKEN


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pb.example.com", "https://pb.example.com"),
        (" https://pb.example.com/ ", "https://pb.example.com"),
        ("https://pb.example.com/_/", "https://pb.example.com"),
        ("https://example.com/pocketbase/api", "https://example.com/pocketbase"),
        ("https://pb.example.com:8090", "https://pb.example.com:8090"),
    ],
)
def test_resolve_instance_url_normalizes_the_url(raw: str, expected: str) -> None:
    assert resolve_instance_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "url_check", "expected_error"),
    [
        ("", (True, None), PocketBaseConfigError),
        ("http://pb.example.com", (True, None), PocketBaseConfigError),
        ("https://admin:pw@pb.example.com", (True, None), PocketBaseConfigError),
        ("https://pb.example.com/?key=1", (True, None), PocketBaseConfigError),
        ("https://pb.internal", (False, "Internal hostname"), PocketBaseConfigError),
        ("https://pb.example.com", (False, UNRESOLVED_HOST_REASON), TemporaryHostResolutionError),
    ],
)
def test_unsafe_urls_fail_before_the_token_is_sent(
    raw: str, url_check: tuple[bool, str | None], expected_error: type[Exception]
) -> None:
    config = PocketBaseSourceConfig(instance_url=raw, auth_token=TOKEN)
    with (
        mock.patch(f"{MODULE}.is_url_allowed", return_value=url_check),
        scripted_network(always(_page([]))) as network,
    ):
        with pytest.raises(expected_error):
            PocketBaseSource().get_schemas(config, team_id=1)
        valid, _message = PocketBaseSource().validate_credentials(config, team_id=1)

    assert valid is False
    assert network.requests_log == []
