from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine

from products.warehouse_sources.sources.scarf import scarf as scarf_transport
from products.warehouse_sources.sources.scarf._config import ScarfSourceConfig
from products.warehouse_sources.sources.scarf.scarf import (
    BACKFILL_MESSAGE,
    OWNER_FORMAT_MESSAGE,
    OWNER_MESSAGE,
    ScarfExportCursor,
    ScarfResumeConfig,
)
from products.warehouse_sources.sources.scarf.settings import LIST_PAGE_SIZE
from products.warehouse_sources.sources.scarf.source import ScarfSource
from products.warehouse_sources.sources.sdk import SourceCursorManager
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)

CONFIG = ScarfSourceConfig(api_token="scarf-token", owner="my-org", backfill_days=2)
HEADER = "id,type,package,version,time,origin_latitude,origin_company,dnt,confidence"


@pytest.fixture(autouse=True)
def frozen_today() -> Iterator[None]:
    with time_machine.travel(datetime(2026, 10, 15, 12, tzinfo=UTC), tick=False):
        yield


def events_by_day(days: dict[str, list[str]]) -> Any:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        assert request.param("start_date") == request.param("end_date")
        rows = days[request.param("start_date") or ""]
        return ScriptedResponse(body="\n".join([HEADER, *rows]).encode(), headers={"Content-Type": "text/csv"})

    return respond


def cursor(stored: ScarfExportCursor | None = None) -> SourceCursorManager[ScarfExportCursor]:
    return SourceCursorManager(ScarfExportCursor, stored, ScarfSource())


def rows_of(result: Any) -> list[dict[str, Any]]:
    return [row for table in result.items for row in table.to_pylist()]


def rows_of_any(result: Any) -> list[dict[str, Any]]:
    return [row for item in result.items for row in (item.to_pylist() if hasattr(item, "to_pylist") else item)]


def _driver(config: ScarfSourceConfig = CONFIG) -> SourceDriver:
    return SourceDriver(ScarfSource(), config)


def test_incremental_events_export_one_day_per_request_and_hand_over_whole_days() -> None:
    manager = cursor()
    result = _driver().run(
        "package_events",
        events_by_day(
            {
                "2026-10-13": [
                    "e1,binary-download,cli,1.2,2026-10-13T08:00:00Z,52.37,Zürich Software GmbH,false,0.9",
                    "e2,binary-download,cli,NA,2026-10-13 09:00:00,,,true,",
                ],
                "2026-10-14": [],
                "2026-10-15": ["e3,binary-download,cli,1.3,2026-10-15T01:00:00Z,,,,"],
            }
        ),
        incremental_field="time",
        db_incremental_field_last_value=datetime(2026, 10, 13, 5, tzinfo=UTC),
        source_cursor=manager,
    )

    assert result.raised is None
    assert result.paths == ["/v2/packages/my-org/events"] * 3
    assert result.params("start_date") == ["2026-10-13", "2026-10-14", "2026-10-15"]
    assert len(result.items) == 2
    assert rows_of(result)[0] == {
        "id": "e1",
        "type": "binary-download",
        "package": "cli",
        "version": "1.2",
        "time": datetime(2026, 10, 13, 8, tzinfo=UTC),
        "origin_latitude": 52.37,
        "origin_company": "Zürich Software GmbH",
        "dnt": False,
        "confidence": 0.9,
    }
    assert [row["dnt"] for row in rows_of(result)] == [False, True, None]
    assert rows_of(result)[1]["version"] == "NA"
    assert rows_of(result)[1]["time"] == datetime(2026, 10, 13, 9, tzinfo=UTC)
    assert result.committed_states[0] == ScarfResumeConfig(day="2026-10-14")
    assert manager.staged == ScarfExportCursor(next_day="2026-10-15")
    assert result.requests[0].headers["authorization"] == "Bearer scarf-token"


def test_the_export_cursor_wins_over_the_watermark_so_idle_days_are_not_exported_again() -> None:
    manager = cursor(ScarfExportCursor(next_day="2026-10-14"))
    result = _driver().run(
        "tracking_pixel_events",
        events_by_day({"2026-10-14": [], "2026-10-15": []}),
        incremental_field="time",
        db_incremental_field_last_value=datetime(2026, 9, 1, tzinfo=UTC),
        source_cursor=manager,
    )

    assert result.params("start_date") == ["2026-10-14", "2026-10-15"]
    assert result.paths[0] == "/v2/tracking-pixels/my-org/events"
    assert manager.staged == ScarfExportCursor(next_day="2026-10-15")


def test_a_configured_lookback_moves_the_export_day_back() -> None:
    result = _driver().run(
        "package_events",
        events_by_day({"2026-10-12": [], "2026-10-13": [], "2026-10-14": [], "2026-10-15": []}),
        incremental_field="time",
        db_incremental_field_last_value=datetime(2026, 10, 12, tzinfo=UTC),
        db_incremental_field_last_value_before_lookback=datetime(2026, 10, 14, tzinfo=UTC),
        source_cursor=cursor(ScarfExportCursor(next_day="2026-10-14")),
    )

    assert result.params("start_date")[0] == "2026-10-12"


@pytest.mark.parametrize(("backfill_days", "first_day"), [(2, "2026-10-13"), (0, "2026-10-15")])
def test_a_full_refresh_reads_the_backfill_window(backfill_days: int, first_day: str) -> None:
    config = ScarfSourceConfig(api_token="scarf-token", owner="my-org", backfill_days=backfill_days)
    days: dict[str, list[str]] = {"2026-10-13": [], "2026-10-14": [], "2026-10-15": []}

    result = _driver(config).run("package_events", events_by_day(days), source_cursor=cursor())

    assert result.params("start_date")[0] == first_day
    assert result.params("start_date")[-1] == "2026-10-15"


def test_resume_starts_at_the_saved_day_without_reading_the_last_day_again() -> None:
    result = _driver().run(
        "package_events",
        events_by_day({"2026-10-14": ["e1,binary-download,cli,1.2,2026-10-14T08:00:00Z,,,,"], "2026-10-15": []}),
        resume_state=ScarfResumeConfig(day="2026-10-14"),
        source_cursor=cursor(),
    )

    assert result.params("start_date") == ["2026-10-14", "2026-10-15"]
    assert [row["id"] for row in rows_of(result)] == ["e1"]


def test_lists_follow_the_next_link_and_refuse_one_that_leaves_scarf() -> None:
    result = _driver().run(
        "packages",
        [
            ScriptedResponse(
                json={
                    "results": [{"id": "p1", "name": "cli"}],
                    "_links": {"next": "https://api.scarf.sh/v2/packages/my-org?after=cli&per_page=100"},
                }
            ),
            ScriptedResponse(
                json={"results": [{"id": "p2", "name": "sdk"}], "_links": {"next": "https://evil.example.com/steal"}}
            ),
        ],
    )

    assert [row["id"] for row in result.rows] == ["p1", "p2"]
    assert result.params("after") == [None, "cli"]
    assert result.params("per_page") == ["100", "100"]
    assert result.raised is not None
    assert all(request.origin == "https://api.scarf.sh" for request in result.requests)


def packages_page(*ids: str, next_link: str | None = None) -> ScriptedResponse:
    links = {"next": next_link} if next_link else {}
    return ScriptedResponse(
        json={"results": [{"id": package_id, "name": package_id} for package_id in ids], "_links": links}
    )


@pytest.mark.parametrize(
    ("schema", "child", "package_type"),
    [("package_domains", "domains", None), ("package_routes", "routes", "file")],
)
def test_per_package_lists_read_every_package_page_and_skip_a_deleted_package(
    schema: str, child: str, package_type: str | None
) -> None:
    result = _driver().run(
        schema,
        route(
            {
                "/v2/packages/my-org": [
                    packages_page("p1", next_link="https://api.scarf.sh/v2/packages/my-org?after=p1&per_page=100"),
                    packages_page("p2", "p3"),
                ],
                f"/v2/packages/my-org/p1/{child}": [ScriptedResponse(json=[{"id": "x1", "created_at": "2026-01-02"}])],
                # p2 was deleted after the package list was read.
                f"/v2/packages/my-org/p2/{child}": [ScriptedResponse(status=404, json={"error": "Not found"})],
                f"/v2/packages/my-org/p3/{child}": [ScriptedResponse(json=[{"id": "x2"}, {"id": "x3"}])],
            }
        ),
    )

    assert result.raised is None
    assert [(row["package_id"], row["id"]) for row in result.rows] == [("p1", "x1"), ("p3", "x2"), ("p3", "x3")]
    package_requests = [request for request in result.requests if request.path == "/v2/packages/my-org"]
    assert [request.param("type") for request in package_requests] == [package_type, None]
    assert [request.param("after") for request in package_requests] == [None, "p1"]


def test_package_routes_page_with_the_last_route_id_until_a_short_page() -> None:
    full_page = [{"id": f"r{i:03}"} for i in range(LIST_PAGE_SIZE)]

    result = _driver().run(
        "package_routes",
        route(
            {
                "/v2/packages/my-org": [packages_page("p1")],
                "/v2/packages/my-org/p1/routes": [
                    ScriptedResponse(json=full_page),
                    ScriptedResponse(json=[{"id": "r100"}]),
                ],
            }
        ),
    )

    assert result.raised is None
    routes = [request for request in result.requests if request.path.endswith("/routes")]
    assert [request.param("after") for request in routes] == [None, f"r{LIST_PAGE_SIZE - 1:03}"]
    assert [request.param("per_page") for request in routes] == [str(LIST_PAGE_SIZE)] * 2
    assert len(result.rows) == LIST_PAGE_SIZE + 1


def test_company_rollup_counts_are_numbers() -> None:
    # A byte order mark and quoted names must not change the column names the types are keyed on.
    body = '\ufeff"company_name","company_domain","funnel_stage","total_events","total_views"\nAcme,acme.example.com,experimentation,12,\n'

    result = _driver().run("company_rollup", [ScriptedResponse(body=body.encode())])

    assert result.paths == ["/v2/packages/my-org/company-rollup"]
    assert rows_of(result) == [
        {
            "company_name": "Acme",
            "company_domain": "acme.example.com",
            "funnel_stage": "experimentation",
            "total_events": 12,
            "total_views": None,
        }
    ]


def test_an_export_without_runs_left_fails_with_the_status_the_source_maps() -> None:
    result = _driver().run(
        "package_events",
        always(ScriptedResponse(status=402, json={"error": "The organization has no Runs remaining."})),
        incremental_field="time",
        db_incremental_field_last_value=datetime(2026, 10, 15, tzinfo=UTC),
        source_cursor=cursor(),
    )

    assert result.raised is not None
    assert "402 Client Error" in str(result.raised)


def test_a_day_too_large_to_hand_over_whole_fails_with_a_clear_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scarf_transport, "MAX_EXPORT_BYTES", 100)
    rows = [f"e{i},binary-download,cli,1.2,2026-10-15T01:00:00Z,,,," for i in range(10)]

    result = _driver().run(
        "package_events",
        events_by_day({"2026-10-15": rows}),
        incremental_field="time",
        db_incremental_field_last_value=datetime(2026, 10, 15, tzinfo=UTC),
        source_cursor=cursor(),
    )

    assert isinstance(result.raised, ValueError)
    assert str(result.raised) == scarf_transport.EXPORT_TOO_LARGE_MESSAGE
    assert result.items == []


@pytest.mark.parametrize(("status", "expected"), [(404, OWNER_MESSAGE)])
def test_validate_credentials_maps_scarf_answers(status: int, expected: str | None) -> None:
    with scripted_network(always(ScriptedResponse(status=status, json={"results": []}))) as network:
        assert ScarfSource().validate_credentials(CONFIG, team_id=1) == (expected is None, expected)

    assert network.requests_log[0].path == "/v2/packages/my-org"


@pytest.mark.parametrize(
    ("owner", "backfill_days", "expected"),
    [("../users/me", 2, OWNER_FORMAT_MESSAGE), ("my-org", -1, BACKFILL_MESSAGE), ("my-org", 10**9, BACKFILL_MESSAGE)],
)
def test_bad_settings_are_refused_without_a_request(owner: str, backfill_days: int, expected: str) -> None:
    config = ScarfSourceConfig(api_token="scarf-token", owner=owner, backfill_days=backfill_days)

    with scripted_network(always(ScriptedResponse(status=200, json={}))) as network:
        assert ScarfSource().validate_credentials(config, team_id=1) == (False, expected)

    assert network.requests_log == []


def rollup_csv(header: str, *rows: str) -> ScriptedResponse:
    return ScriptedResponse(body="\n".join([header, *rows]).encode(), headers={"Content-Type": "text/csv"})


@pytest.mark.parametrize(
    ("schema", "response", "path", "end_date", "fixed_params", "expected_row"),
    [
        (
            "company_package_rollup",
            rollup_csv(
                "date,package,package_name,company,company_domain,total,total_unique",
                "2026-10-14,p1,cli,Acme,acme.example.com,7,3",
            ),
            "/v2/companies/my-org/package-rollup",
            "2026-10-15",
            {"rollup": "daily"},
            {
                "date": date(2026, 10, 14),
                "package": "p1",
                "package_name": "cli",
                "company": "Acme",
                "company_domain": "acme.example.com",
                "total": 7,
                "total_unique": 3,
            },
        ),
        (
            "company_pixel_rollup",
            rollup_csv(
                "date,pixel,pixel_name,company,company_domain,total,total_unique",
                "2026-10-14T00:00:00Z,px1,docs,Acme,acme.example.com,12,",
            ),
            "/v2/companies/my-org/pixel-rollup",
            "2026-10-15",
            {"rollup": "daily"},
            {
                "date": date(2026, 10, 14),
                "pixel": "px1",
                "pixel_name": "docs",
                "company": "Acme",
                "company_domain": "acme.example.com",
                "total": 12,
                "total_unique": None,
            },
        ),
        (
            "daily_aggregates",
            ScriptedResponse(
                json={"data": [{"date": "2026-10-14", "artifact": "p1", "artifact_type": "package", "total": 40}]}
            ),
            "/v3/insights/my-org/aggregations/export",
            # The v3 export reads end_date as exclusive, so tomorrow is sent to include today.
            "2026-10-16",
            {"rollup": "daily", "breakdown": "by-total", "format": "json"},
            {"date": date(2026, 10, 14), "artifact": "p1", "artifact_type": "package", "total": 40},
        ),
    ],
)
def test_rollup_exports_read_from_the_watermark_day_and_type_the_date(
    schema: str,
    response: ScriptedResponse,
    path: str,
    end_date: str,
    fixed_params: dict[str, str],
    expected_row: dict[str, Any],
) -> None:
    result = _driver().run(
        schema,
        [response],
        incremental_field="date",
        db_incremental_field_last_value=date(2026, 10, 14),
    )

    assert result.raised is None
    assert result.paths == [path]
    assert result.params("start_date") == ["2026-10-14"]
    assert result.params("end_date") == [end_date]
    for name, value in fixed_params.items():
        assert result.params(name) == [value]
    assert rows_of_any(result) == [expected_row]
    assert result.response is not None and result.response.sort_mode is None


def test_a_long_rollup_backfill_is_split_into_windows_the_export_accepts() -> None:
    config = ScarfSourceConfig(api_token="scarf-token", owner="my-org", backfill_days=800)
    header = "date,package,package_name,company,company_domain,total,total_unique"

    result = _driver(config).run(
        "company_package_rollup",
        [
            rollup_csv(header, "2024-08-07,p1,cli,Acme,acme.example.com,1,1"),
            rollup_csv(header),
            rollup_csv(header, "2026-10-15,p1,cli,Acme,acme.example.com,2,1"),
        ],
    )

    assert result.raised is None
    assert result.params("start_date") == ["2024-08-06", "2025-08-07", "2026-08-08"]
    assert result.params("end_date") == ["2025-08-06", "2026-08-07", "2026-10-15"]
    assert [row["total"] for row in rows_of_any(result)] == [1, 2]
    assert result.committed_states[0] == ScarfResumeConfig(day="2025-08-07")


def test_a_resumed_rollup_export_starts_at_the_saved_window() -> None:
    result = _driver().run(
        "daily_aggregates",
        [ScriptedResponse(json={"data": []})],
        resume_state=ScarfResumeConfig(day="2026-10-15"),
    )

    assert result.raised is None
    assert result.params("start_date") == ["2026-10-15"]
    assert result.items == []
