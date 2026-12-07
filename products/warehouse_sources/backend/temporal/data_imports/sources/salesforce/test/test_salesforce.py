from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from unittest import mock

from parameterized import parameterized
from requests import Request

from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    DriveResult,
    ScriptedResponse,
    SourceDriver,
    route,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.salesforce import (
    SalesforceSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce import auth
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.salesforce import (
    SalesforceEndpointPaginator,
    SalesforceResumeConfig,
    _discovered_resource,
    get_resource,
    salesforce_source,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.source import SalesforceSource
from products.warehouse_sources.backend.types import IncrementalFieldType

INSTANCE_URL = "https://example.my.salesforce.com"
QUERY_PATH = "/services/data/v61.0/query"


def _mock_response(records: list[dict[str, Any]]) -> mock.MagicMock:
    response = mock.MagicMock()
    response.json.return_value = {"records": records}
    return response


def _mock_empty_response() -> mock.MagicMock:
    response = mock.MagicMock()
    response.json.return_value = {"records": []}
    return response


def _two_records(model: str = "Account") -> list[dict[str, Any]]:
    return [
        {"Id": "001A0", "attributes": {"type": model}},
        {"Id": "001B9", "attributes": {"type": model}},
    ]


class TestSalesforceEndpointPaginator:
    def test_update_request_incremental_caches_date_filter(self) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=True)
        paginator.update_state(_mock_response(_two_records("Account")))

        initial_query = (
            "SELECT FIELDS(ALL) FROM Account WHERE SystemModstamp >= 2024-01-01T00:00:00.000+0000 "
            "ORDER BY Id ASC LIMIT 200"
        )
        request = Request(method="GET", url=f"{INSTANCE_URL}{QUERY_PATH}", params={"q": initial_query})
        paginator.update_request(request)

        assert paginator._date_filter == "2024-01-01T00:00:00.000+0000"
        assert request.params == {
            "q": (
                "SELECT FIELDS(ALL) FROM Account WHERE Id > '001B9' "
                "AND SystemModstamp >= 2024-01-01T00:00:00.000+0000 ORDER BY Id ASC LIMIT 200"
            ),
        }

    def test_update_request_incremental_without_date_filter_raises(self) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=True)
        paginator.update_state(_mock_response(_two_records("Account")))

        request = Request(
            method="GET",
            url=f"{INSTANCE_URL}{QUERY_PATH}",
            params={"q": "SELECT FIELDS(ALL) FROM Account ORDER BY Id ASC LIMIT 200"},
        )

        with pytest.raises(ValueError, match="No date filter found"):
            paginator.update_request(request)

    def test_update_request_no_op_when_no_next_page(self) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=False)
        paginator.update_state(_mock_empty_response())

        request = Request(method="GET", url=f"{INSTANCE_URL}{QUERY_PATH}", params={"q": "anything"})
        paginator.update_request(request)

        assert request.url == f"{INSTANCE_URL}{QUERY_PATH}"
        assert request.params == {"q": "anything"}

    @parameterized.expand(
        [
            ("fresh_paginator", False, False, None, None),
            (
                "after_update_non_incremental",
                False,
                True,
                None,
                {"model_name": "Account", "last_record_id": "001B9"},
            ),
            ("incremental_without_date_filter_not_safe", True, True, None, None),
            (
                "incremental_with_date_filter",
                True,
                True,
                "2024-01-01T00:00:00.000+0000",
                {
                    "model_name": "Account",
                    "last_record_id": "001B9",
                    "date_filter": "2024-01-01T00:00:00.000+0000",
                },
            ),
        ]
    )
    def test_get_resume_state(
        self,
        _name: str,
        incremental: bool,
        advance: bool,
        date_filter: Optional[str],
        expected: Optional[dict[str, Any]],
    ) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=incremental)
        if advance:
            paginator.update_state(_mock_response(_two_records("Account")))
        if date_filter is not None:
            paginator._date_filter = date_filter

        assert paginator.get_resume_state() == expected

    def test_init_request_raises_when_resumed_incremental_state_lacks_date_filter(self) -> None:
        # Guards against stale resume state written by an older version that omits
        # ``date_filter`` — resuming without it would silently drop the
        # ``SystemModstamp`` predicate and over-fetch records.
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=True)
        paginator.set_resume_state({"model_name": "Lead", "last_record_id": "00QXYZ"})

        request = Request(method="GET", url=f"{INSTANCE_URL}{QUERY_PATH}", params={"q": "initial"})

        with pytest.raises(ValueError, match="date_filter is required"):
            paginator.init_request(request)

    def test_set_resume_state_ignores_incomplete(self) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=False)
        paginator.set_resume_state({"model_name": "Lead"})

        assert paginator._model_name is None
        assert paginator._last_record_id is None
        assert paginator.get_resume_state() is None

    @parameterized.expand(
        [
            ("fresh_run", False),
            ("seeded_run", True),
        ]
    )
    def test_init_request(self, _name: str, seed: bool) -> None:
        paginator = SalesforceEndpointPaginator(should_use_incremental_field=False)
        request = Request(method="GET", url=f"{INSTANCE_URL}{QUERY_PATH}", params={"q": "initial"})

        if seed:
            paginator.set_resume_state({"model_name": "Lead", "last_record_id": "00QXYZ"})

        paginator.init_request(request)

        assert request.url == f"{INSTANCE_URL}{QUERY_PATH}"
        if seed:
            assert request.params == {
                "q": "SELECT FIELDS(ALL) FROM Lead WHERE Id > '00QXYZ' ORDER BY Id ASC LIMIT 200",
            }
        else:
            assert request.params == {"q": "initial"}


class TestSalesforceSourceResumeWiring:
    def _build_manager(self, can_resume: bool, loaded: Optional[SalesforceResumeConfig]) -> mock.MagicMock:
        manager = mock.MagicMock()
        manager.can_resume.return_value = can_resume
        manager.load_state.return_value = loaded
        return manager

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.salesforce.rest_api_resource"
    )
    def test_resume_run_seeds_paginator_from_saved_state(self, mock_rest: mock.MagicMock) -> None:
        loaded = SalesforceResumeConfig(
            model_name="Account",
            last_record_id="001ZZZ",
            date_filter="2024-01-01T00:00:00.000+0000",
        )
        manager = self._build_manager(can_resume=True, loaded=loaded)

        salesforce_source(
            instance_url=INSTANCE_URL,
            access_token="token",
            refresh_token="refresh",
            endpoint="Account",
            team_id=1,
            job_id="job-1",
            db_incremental_field_last_value=None,
            resumable_source_manager=manager,
            api_version="v61.0",
            should_use_incremental_field=True,
        )

        _args, kwargs = mock_rest.call_args
        assert kwargs["initial_paginator_state"] == {
            "model_name": "Account",
            "last_record_id": "001ZZZ",
            "date_filter": "2024-01-01T00:00:00.000+0000",
        }

    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.salesforce.rest_api_resource"
    )
    def test_resume_hook_persists_checkpoint(self, mock_rest: mock.MagicMock) -> None:
        manager = self._build_manager(can_resume=False, loaded=None)

        salesforce_source(
            instance_url=INSTANCE_URL,
            access_token="token",
            refresh_token="refresh",
            endpoint="Account",
            team_id=1,
            job_id="job-1",
            db_incremental_field_last_value=None,
            resumable_source_manager=manager,
            api_version="v61.0",
            should_use_incremental_field=True,
        )

        _args, kwargs = mock_rest.call_args
        resume_hook = kwargs["resume_hook"]

        resume_hook(
            {
                "model_name": "Account",
                "last_record_id": "001ZZZ",
                "date_filter": "2024-01-01T00:00:00.000+0000",
            }
        )
        manager.save_state.assert_called_once_with(
            SalesforceResumeConfig(
                model_name="Account",
                last_record_id="001ZZZ",
                date_filter="2024-01-01T00:00:00.000+0000",
            )
        )

        manager.save_state.reset_mock()
        resume_hook(None)
        manager.save_state.assert_not_called()

        resume_hook({"model_name": "Account"})
        manager.save_state.assert_not_called()


class TestSalesforceApiVersionDispatch:
    @parameterized.expand(
        [
            ("legacy", "v61.0", "/services/data/v61.0/query"),
            ("current", "v67.0", "/services/data/v67.0/query"),
            ("retired_pin", "v68.0", "/services/data/v68.0/query"),
        ]
    )
    def test_get_resource_path_uses_api_version(self, _name: str, api_version: str, expected_path: str) -> None:
        resource = get_resource("Account", should_use_incremental_field=False, api_version=api_version)

        endpoint = resource["endpoint"]
        assert isinstance(endpoint, dict)
        assert endpoint["path"] == expected_path

    @parameterized.expand([("v61.0",), ("v67.0",), ("v68.0",)])
    @mock.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.salesforce.rest_api_resource"
    )
    def test_salesforce_source_threads_api_version_into_request_path(
        self, api_version: str, mock_rest: mock.MagicMock
    ) -> None:
        manager = mock.MagicMock()
        manager.can_resume.return_value = False
        manager.load_state.return_value = None

        salesforce_source(
            instance_url=INSTANCE_URL,
            access_token="token",
            refresh_token="refresh",
            endpoint="Account",
            team_id=1,
            job_id="job-1",
            db_incremental_field_last_value=None,
            resumable_source_manager=manager,
            api_version=api_version,
            should_use_incremental_field=False,
        )

        config = mock_rest.call_args[0][0]
        assert config["resources"][0]["endpoint"]["path"] == f"/services/data/{api_version}/query"


class TestDiscoveredSalesforceSync:
    @parameterized.expand(
        [
            ("standard_full_refresh", "BusinessHours", None),
            ("custom_last_modified", "FieldNote__c", "LastModifiedDate"),
        ]
    )
    def test_walks_pages_and_resumes_with_the_same_query(
        self, _case: str, object_name: str, incremental_field: str | None
    ) -> None:
        source = SalesforceSource()
        driver = SourceDriver(source, SalesforceSourceConfig(salesforce_integration_id=27))
        integration = SimpleNamespace(
            kind="salesforce",
            access_token="stale-token",
            refresh_token="fake-refresh-token",
            config={"instance_url": INSTANCE_URL},
        )
        watermark = datetime(2024, 1, 1, tzinfo=UTC)
        fields = [{"name": "Id", "type": "id", "filterable": True, "sortable": True}]
        if incremental_field:
            fields.append({"name": incremental_field, "type": "datetime", "filterable": True, "sortable": True})
        describe_path = f"/services/data/v61.0/sobjects/{object_name}/describe"
        describe = ScriptedResponse(json={"name": object_name, "queryable": True, "fields": fields})
        token = ScriptedResponse(json={"access_token": "fresh-token"})
        rows = [{"Id": f"a00{index:015d}", "attributes": {"type": object_name}} for index in range(400)]
        if incremental_field:
            for row in rows:
                row[incremental_field] = "2024-01-02T00:00:00.000+0000"

        first = ScriptedResponse(json={"done": True, "records": rows[:200]})
        second = ScriptedResponse(json={"done": True, "records": rows[200:]})
        terminal = ScriptedResponse(json={"done": True, "records": []})

        def run(pages: list[ScriptedResponse], checkpoint: SalesforceResumeConfig | None = None) -> DriveResult:
            return driver.run(
                object_name,
                route(
                    {
                        "/services/oauth2/token": [token] * 3,
                        describe_path: [describe],
                        QUERY_PATH: pages,
                    }
                ),
                api_version="v61.0",
                incremental_field=incremental_field,
                incremental_field_type=IncrementalFieldType.DateTime if incremental_field else None,
                db_incremental_field_last_value=watermark if incremental_field else None,
                resume_state=checkpoint,
            )

        with (
            mock.patch.object(source, "get_oauth_integration", return_value=integration),
            mock.patch.object(
                auth,
                "_salesforce_app_credentials",
                return_value={"client_id": "fake-id", "client_secret": "fake-secret"},
            ),
        ):
            result = run([first, second, terminal])
            assert result.raised is None
            assert [row["Id"] for row in result.rows] == [row["Id"] for row in rows]
            checkpoint = result.committed_states[0]
            assert checkpoint.last_record_id == rows[199]["Id"]
            resumed = run([second, terminal], checkpoint)

        assert resumed.raised is None
        assert [row["Id"] for row in resumed.rows] == [row["Id"] for row in rows[200:]]
        assert result.response is not None
        assert result.response.primary_keys == (["id"] if incremental_field else None)

        for extraction, previous_ids in (
            (result, [None, rows[199]["Id"], rows[399]["Id"]]),
            (resumed, [rows[199]["Id"], rows[399]["Id"]]),
        ):
            data_requests = [request for request in extraction.requests if request.path != "/services/oauth2/token"]
            assert [request.path for request in data_requests] == [describe_path] + [QUERY_PATH] * len(previous_ids)
            assert {request.headers.get("authorization") for request in data_requests} == {"Bearer fresh-token"}
            for request, previous_id in zip(data_requests[1:], previous_ids, strict=True):
                query = request.param("q")
                assert query is not None
                where = [f"Id > '{previous_id}'"] if previous_id else []
                if incremental_field:
                    assert f"{incremental_field} >= " in query
                    date_value = query.split(f"{incremental_field} >= ", 1)[1].split()[0]
                    assert datetime.fromisoformat(date_value) == watermark
                    where.append(f"{incremental_field} >= {date_value}")
                condition = f" WHERE {' AND '.join(where)}" if where else ""
                assert query == f"SELECT FIELDS(ALL) FROM {object_name}{condition} ORDER BY Id ASC LIMIT 200"


def test_discovered_incremental_query_treats_a_naive_watermark_as_utc() -> None:
    resource = _discovered_resource("FieldNote__c", "LastModifiedDate", "v61.0")
    query_param: Any = resource["endpoint"]["params"]["q"]  # type: ignore[index]
    convert = query_param["convert"]

    assert convert(datetime(2024, 1, 1)) == convert(datetime(2024, 1, 1, tzinfo=UTC))
    assert "LastModifiedDate >= 2024-01-01T00:00:00+00:00 " in convert(datetime(2024, 1, 1))
