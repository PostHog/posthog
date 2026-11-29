from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from requests import HTTPError

from products.warehouse_sources.sources.revolut_business.revolut_business import (
    RevolutBusinessResumeConfig,
    validate_credentials,
)
from products.warehouse_sources.sources.revolut_business.source import RevolutBusinessSource
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    Script,
    ScriptedResponse,
    SourceDriver,
    route,
    scripted_network,
)

BOUNDARY = datetime(2026, 1, 1, 0, 0, 0, 500250, tzinfo=UTC)
NEXT_BOUND = "2026-01-01T00:00:00.501Z"


def run(
    endpoint: str,
    script: Script,
    resume_state: RevolutBusinessResumeConfig | None = None,
    environment: str = "production",
    **inputs: Any,
) -> DriveResult:
    source = RevolutBusinessSource()
    config = source.parse_config({"api_key": "test-api-key", "environment": environment})
    return SourceDriver(source, config).run(endpoint, script, resume_state=resume_state, **inputs)


def stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def row(row_id: str, field: str, value: datetime) -> dict[str, str]:
    return {"id": row_id, field: stamp(value)}


@pytest.mark.parametrize(
    "endpoint,path,field,size_param,size,bound_param",
    [
        ("transactions", "/transactions", "created_at", "count", 1000, "to"),
        ("expenses", "/expenses", "expense_date", "count", 500, "to"),
        ("cards", "/cards", "created_at", "limit", 100, "created_before"),
        ("team_members", "/team-members", "created_at", "limit", 1000, "created_before"),
    ],
)
@pytest.mark.parametrize("resume", [False, True])
def test_timestamp_bound_pages_keep_rows_that_share_the_boundary(
    endpoint: str, path: str, field: str, size_param: str, size: int, bound_param: str, resume: bool
) -> None:
    first_page = [row(f"a-{i}", field, BOUNDARY + timedelta(seconds=size - i)) for i in range(size - 2)]
    # The next bound is a whole millisecond above the boundary, so it reads the same-millisecond row again.
    first_page += [row("same-ms", field, BOUNDARY + timedelta(microseconds=300)), row("boundary-1", field, BOUNDARY)]
    last_page = [
        row("same-ms", field, BOUNDARY + timedelta(microseconds=300)),
        row("boundary-1", field, BOUNDARY),
        row("boundary-2", field, BOUNDARY),
        row("older", field, BOUNDARY - timedelta(days=40)),
    ]
    pages = [last_page] if resume else [first_page, last_page]
    result = run(
        endpoint,
        route({path: [ScriptedResponse(json=page) for page in pages]}),
        RevolutBusinessResumeConfig(paginator_state={"bound": NEXT_BOUND, "seen_ids": ["boundary-1", "same-ms"]})
        if resume
        else None,
    )

    assert result.raised is None
    assert [r["id"] for r in result.rows] == [
        r["id"] for r in (last_page[2:] if resume else first_page + last_page[2:])
    ]
    expected_queries = [{size_param: (str(size),), bound_param: (NEXT_BOUND,)}]
    if not resume:
        expected_queries.insert(0, {size_param: (str(size),)})
        assert result.committed_states[0].paginator_state == {
            "bound": NEXT_BOUND,
            "seen_ids": ["boundary-1", "same-ms"],
        }
    assert [request.query for request in result.requests] == expected_queries


@pytest.mark.parametrize("field_value", [None, "not a date"])
def test_timestamp_pagination_fails_on_a_row_without_a_readable_timestamp(field_value: str | None) -> None:
    page = [row(f"a-{i}", "created_at", BOUNDARY - timedelta(seconds=i)) for i in range(99)]
    page.append({"id": "broken", "created_at": field_value})  # type: ignore[dict-item]
    result = run("cards", route({"/cards": [ScriptedResponse(json=page)]}))

    assert isinstance(result.raised, ValueError)
    assert "created_at" in str(result.raised)


def test_full_page_within_one_millisecond_cannot_advance() -> None:
    page = [row(f"a-{i}", "created_at", BOUNDARY + timedelta(microseconds=i)) for i in range(100)]
    result = run("cards", route({"/cards": [ScriptedResponse(json=page), ScriptedResponse(json=page)]}))

    assert isinstance(result.raised, ValueError)
    assert "cannot move to the next page" in str(result.raised)
    assert len(result.requests) == 2


@pytest.mark.parametrize(
    "inputs,expected_from,raises",
    [
        ({"incremental_field": "created_at", "should_use_incremental_field": False}, None, False),
        ({"incremental_field": "created_at", "db_incremental_field_last_value": None}, None, False),
        (
            {"incremental_field": "created_at", "db_incremental_field_last_value": "2026-03-10T12:00:00.123456Z"},
            "2026-03-03T12:00:00.123Z",
            False,
        ),
        (
            {
                "incremental_field": "created_at",
                "db_incremental_field_last_value": datetime(2026, 3, 10, 12, tzinfo=UTC),
            },
            "2026-03-03T12:00:00.000Z",
            False,
        ),
        (
            {"incremental_field": "updated_at", "db_incremental_field_last_value": "2026-03-10T12:00:00Z"},
            None,
            True,
        ),
    ],
)
def test_transactions_incremental_reads_from_the_watermark_minus_a_week(
    inputs: dict[str, Any], expected_from: str | None, raises: bool
) -> None:
    result = run("transactions", route({"/transactions": [ScriptedResponse(json=[])]}), **inputs)

    if raises:
        assert isinstance(result.raised, ValueError)
        assert result.requests == []
        return
    assert result.raised is None
    expected = {"count": ("1000",)}
    if expected_from is not None:
        expected["from"] = (expected_from,)
    assert [request.query for request in result.requests] == [expected]


def test_incremental_transactions_keep_the_lower_bound_on_every_page() -> None:
    first_page = [row(f"a-{i}", "created_at", BOUNDARY - timedelta(seconds=i)) for i in range(1000)]
    result = run(
        "transactions",
        route({"/transactions": [ScriptedResponse(json=first_page), ScriptedResponse(json=[])]}),
        incremental_field="created_at",
        db_incremental_field_last_value="2025-12-20T00:00:00Z",
    )

    assert result.raised is None
    assert result.params("from") == ["2025-12-13T00:00:00.000Z", "2025-12-13T00:00:00.000Z"]
    assert result.params("to") == [None, "2025-12-31T23:43:21.501Z"]


@pytest.mark.parametrize("resume", [False, True])
def test_labels_walk_every_group_page_and_keep_the_group_id(resume: bool) -> None:
    result = run(
        "labels",
        route(
            {
                "/label-groups": [
                    ScriptedResponse(json={"label_groups": [{"id": "group-a"}], "next_page_token": "p2"}),
                    ScriptedResponse(json={"label_groups": [{"id": "group-b"}]}),
                ],
                "/label-groups/group-a/labels": [
                    ScriptedResponse(json={"labels": [{"id": "label-1", "name": "HR"}], "next_page_token": "l2"}),
                    ScriptedResponse(json={"labels": [{"id": "label-2", "name": None}]}),
                ],
                "/label-groups/group-b/labels": [ScriptedResponse(json={"labels": [{"id": "label-1"}]})],
            }
        ),
        RevolutBusinessResumeConfig(
            paginator_state={
                "completed": ["/label-groups/group-a/labels"],
                "current": None,
                "child_state": None,
            }
        )
        if resume
        else None,
    )

    expected = [("group-b", "label-1")]
    if not resume:
        expected = [("group-a", "label-1"), ("group-a", "label-2"), *expected]
    assert result.raised is None
    assert result.response is not None and result.response.primary_keys == ["label_group_id", "id"]
    assert [(r["label_group_id"], r["id"]) for r in result.rows] == expected
    assert [request.query for request in result.requests if request.path.endswith("/labels")] == (
        [{"limit": ("500",)}]
        if resume
        else [{"limit": ("500",)}, {"limit": ("500",), "page_token": ("l2",)}, {"limit": ("500",)}]
    )
    assert [request.query for request in result.requests if request.path.endswith("/label-groups")] == [
        {"limit": ("500",)},
        {"limit": ("500",), "page_token": ("p2",)},
    ]


@pytest.mark.parametrize(
    "endpoint,body",
    [
        ("accounts", {"accounts": []}),
        ("transactions", {"transactions": []}),
        ("tax_rates", []),
        ("payment_drafts", []),
    ],
)
def test_changed_response_shape_fails_instead_of_replacing_with_empty_table(endpoint: str, body: object) -> None:
    result = run(endpoint, [ScriptedResponse(json=body)])

    assert isinstance(result.raised, ValueError)


def test_payment_drafts_ask_for_drafts_from_every_source() -> None:
    result = run("payment_drafts", [ScriptedResponse(json={"payment_orders": [{"id": "draft-1"}]})])

    assert result.raised is None
    assert result.rows == [{"id": "draft-1"}]
    assert [request.query for request in result.requests] == [{"source": ("all",)}]


@pytest.mark.parametrize(
    "status,schema_name,valid,message",
    [
        (200, None, True, None),
        (401, None, False, "rejected the API key"),
        (401, "transactions", False, "rejected the API key"),
        (403, None, True, None),
        (403, "transactions", False, "read permission"),
    ],
)
@pytest.mark.parametrize("environment,host", [("production", "b2b"), ("sandbox", "sandbox-b2b")])
def test_credential_probe_status_mapping(
    status: int, schema_name: str | None, valid: bool, message: str | None, environment: str, host: str
) -> None:
    with scripted_network(
        [ScriptedResponse(status=status, json=[] if status == 200 else {"code": status, "message": "Forbidden"})]
    ) as network:
        result, error = validate_credentials("test-api-key", environment, schema_name)

    assert result is valid
    if message:
        assert error is not None and message in error
    else:
        assert error is None
    request = network.requests_log[0]
    assert request.origin == f"https://{host}.revolut.com"
    assert request.path == ("/api/1.0/transactions" if schema_name else "/api/1.0/accounts")
    assert dict(request.query) == ({"count": ("1",)} if schema_name else {})
    assert request.headers["authorization"] == "Bearer test-api-key"


@pytest.mark.parametrize(
    "parent,child_status,valid", [([], None, True), ([{"id": "group-a"}], 200, True), ([{"id": "group-a"}], 403, False)]
)
def test_labels_permission_probe_uses_an_existing_group(
    parent: list[dict[str, str]], child_status: int | None, valid: bool
) -> None:
    responses: dict[str, list[ScriptedResponse]] = {"/label-groups": [ScriptedResponse(json={"label_groups": parent})]}
    if child_status is not None:
        responses["/label-groups/group-a/labels"] = [ScriptedResponse(status=child_status, json={"labels": []})]
    with scripted_network(route(responses)) as network:
        result, error = validate_credentials("test-api-key", "production", "labels")

    assert result is valid
    assert (error is None) is valid
    assert len(network.requests_log) == (1 if child_status is None else 2)


@pytest.mark.parametrize(
    "api_key,environment,schema_name,message",
    [
        ("", "production", None, "without spaces"),
        ("test key", "production", None, "without spaces"),
        ("test​key", "production", None, "without spaces"),
        ("test-api-key", "sandbox", "expenses", "only provides expenses in the Production environment"),
    ],
)
def test_unusable_setup_is_rejected_without_http(
    api_key: str, environment: str, schema_name: str | None, message: str
) -> None:
    with scripted_network([]) as network:
        valid, error = validate_credentials(api_key, environment, schema_name)

    assert not valid
    assert error and message in error
    assert network.requests_log == []


def test_environment_cannot_retarget_the_api_key() -> None:
    with scripted_network([]) as network:
        with pytest.raises(ValueError, match="Production or Sandbox"):
            validate_credentials("test-api-key", "https://example.com")
    assert network.requests_log == []


def test_unexpected_probe_failure_is_not_a_credential_error() -> None:
    with scripted_network([ScriptedResponse(status=404, json={"code": 404, "message": "Not found"})]):
        with pytest.raises(HTTPError):
            validate_credentials("test-api-key", "production")
