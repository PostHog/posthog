from collections.abc import Mapping
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from unittest.mock import MagicMock

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.sage_hr import sage_hr
from products.warehouse_sources.sources.sage_hr.sage_hr import (
    SageHRResumeConfig,
    SageHRRetryableError,
    check_access,
    get_rows,
    normalize_subdomain,
    sage_hr_source,
    validate_credentials,
)
from products.warehouse_sources.sources.sage_hr.settings import ENDPOINTS, SAGE_HR_ENDPOINTS
from products.warehouse_sources.sources.sdk import RetryableHTTPError, SyncWindow

# Call the undecorated function so the tenacity retry/backoff wrapper doesn't slow failure-path tests.
_fetch_page_unwrapped = sage_hr._fetch_page.__wrapped__  # type: ignore[attr-defined]


class _FakeResumableManager:
    def __init__(self, state: SageHRResumeConfig | None = None) -> None:
        self._state = state
        self.saved: list[SageHRResumeConfig] = []

    def can_resume(self) -> bool:
        return self._state is not None

    def load_state(self) -> SageHRResumeConfig | None:
        return self._state

    def save_state(self, data: SageHRResumeConfig) -> None:
        self.saved.append(data)

    def safe_point(self) -> None:
        pass


class TestNormalizeSubdomain:
    @parameterized.expand(
        [
            ("bare", "acme", "acme"),
            ("full_host", "acme.sage.hr", "acme"),
            ("https_prefix", "https://acme.sage.hr/", "acme"),
            ("whitespace", "  acme  ", "acme"),
            ("hyphenated", "acme-co", "acme-co"),
        ]
    )
    def test_accepts_and_cleans_valid_input(self, _name: str, raw: str, expected: str) -> None:
        assert normalize_subdomain(raw) == expected

    @parameterized.expand(
        [
            ("path_injection", "acme.sage.hr/../internal"),
            ("other_domain", "evil.com"),
            ("embedded_at", "acme@evil.com"),
            ("empty", ""),
            ("space_inside", "ac me"),
        ]
    )
    def test_rejects_host_retargeting_input(self, _name: str, raw: str) -> None:
        # The subdomain becomes the request host carrying the API key — anything that isn't a single
        # DNS label must be rejected before a URL is built.
        with pytest.raises(ValueError):
            normalize_subdomain(raw)


class TestFetchPage:
    def _session_returning(self, status_code: int, body: Any = None) -> MagicMock:
        response = MagicMock()
        response.status_code = status_code
        response.ok = status_code < 400
        response.json.return_value = body if body is not None else {"data": []}
        response.text = ""
        response.raise_for_status.side_effect = (
            requests.HTTPError(f"{status_code} error", response=response) if status_code >= 400 else None
        )
        session = MagicMock()
        session.get.return_value = response
        return session

    @parameterized.expand([("rate_limited", 429), ("server_error", 500), ("bad_gateway", 503)])
    def test_retryable_statuses_raise_retryable_error(self, _name: str, status: int) -> None:
        session = self._session_returning(status)
        with pytest.raises(RetryableHTTPError):
            _fetch_page_unwrapped(session, "https://acme.sage.hr/api/employees?page=1", MagicMock())

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403), ("not_found", 404)])
    def test_client_errors_raise_for_status(self, _name: str, status: int) -> None:
        session = self._session_returning(status)
        with pytest.raises(requests.HTTPError):
            _fetch_page_unwrapped(session, "https://acme.sage.hr/api/employees?page=1", MagicMock())

    @parameterized.expand(
        [
            ("null_next_page", {"data": [{"id": 1}], "meta": {"current_page": 2, "next_page": None}}),
            ("missing_meta", {"data": [{"id": 1}]}),
            ("non_dict_meta", {"data": [{"id": 1}], "meta": "nope"}),
        ]
    )
    def test_last_or_unpaginated_page_yields_none_next_page(self, _name: str, body: dict) -> None:
        session = self._session_returning(200, body)
        items, next_page = _fetch_page_unwrapped(session, "https://acme.sage.hr/api/employees", MagicMock())
        assert items == [{"id": 1}]
        assert next_page is None

    @parameterized.expand(
        [
            ("non_dict_body", [{"id": 1}]),
            ("non_list_data", {"data": {"id": 1}}),
        ]
    )
    def test_unexpected_payload_is_retryable(self, _name: str, body: Any) -> None:
        session = self._session_returning(200, body)
        with pytest.raises(SageHRRetryableError):
            _fetch_page_unwrapped(session, "https://acme.sage.hr/api/employees", MagicMock())


class TestGetRows:
    @staticmethod
    def _collect(
        manager: _FakeResumableManager,
        monkeypatch: Any,
        pages: Mapping[str, tuple[list[dict], int | None]],
        endpoint: str,
        requested: list[str] | None = None,
    ) -> list[dict]:
        """Drive get_rows with _fetch_page faked by URL query string (sorted for determinism)."""

        def fake_fetch(session: Any, url: str, logger: Any) -> tuple[list[dict], int | None]:
            parsed = urlparse(url)
            key = "&".join(f"{k}={v[0]}" for k, v in sorted(parse_qs(parsed.query).items()))
            if requested is not None:
                requested.append(key)
            return pages[key]

        monkeypatch.setattr(sage_hr, "_fetch_page", fake_fetch)
        monkeypatch.setattr(sage_hr, "make_tracked_session", lambda **kwargs: MagicMock())

        rows: list[dict] = []
        for batch in get_rows(
            subdomain="acme",
            api_key="sage-key",
            endpoint=endpoint,
            logger=MagicMock(),
            resumable_source_manager=manager,  # type: ignore[arg-type]
        ):
            rows.extend(batch)
        return rows

    def test_follows_next_page_until_null(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        pages = {"page=1": ([{"id": 1}], 2), "page=2": ([{"id": 2}], None)}
        rows = self._collect(manager, monkeypatch, pages, "employees")
        assert rows == [{"id": 1}, {"id": 2}]
        # State is saved after the first page (advancing to page 2), then the null next_page stops us.
        assert [(s.next_page, s.window_from) for s in manager.saved] == [(2, None)]

    def test_unpaginated_endpoint_fetches_once_without_page_param(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        requested: list[str] = []
        rows = self._collect(manager, monkeypatch, {"": ([{"id": 1}], None)}, "leave_policies", requested)
        assert rows == [{"id": 1}]
        assert requested == [""]
        assert manager.saved == []


class TestWindowedLeaveRequests:
    RANGE = SyncWindow(start=date(2024, 1, 1), end=date(2024, 3, 31))

    def _collect(
        self,
        manager: _FakeResumableManager,
        monkeypatch: Any,
        pages: Mapping[str, tuple[list[dict], int | None]],
        requested: list[str] | None = None,
    ) -> list[dict]:
        monkeypatch.setattr(sage_hr, "_leave_window_range", lambda: self.RANGE)
        return TestGetRows._collect(manager, monkeypatch, pages, "leave_requests", requested)

    def test_paginates_within_a_window_and_saves_state_after_yield(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        pages = {
            "from=2024-01-01&page=1&to=2024-02-29": ([{"id": 1}], 2),
            "from=2024-01-01&page=2&to=2024-02-29": ([{"id": 2}], None),
            "from=2024-03-01&page=1&to=2024-03-31": ([], None),
        }
        rows = self._collect(manager, monkeypatch, pages)
        assert rows == [{"id": 1}, {"id": 2}]
        assert [(s.next_page, s.window_from) for s in manager.saved] == [(2, "2024-01-01"), (1, "2024-03-01")]

    def test_dedupes_rows_returned_by_adjacent_windows(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        # A request spanning the window boundary comes back from both windows; full-refresh batches
        # append without merging, so the second occurrence must be dropped.
        pages = {
            "from=2024-01-01&page=1&to=2024-02-29": ([{"id": 1}, {"id": 7}], None),
            "from=2024-03-01&page=1&to=2024-03-31": ([{"id": 7}, {"id": 2}], None),
        }
        rows = self._collect(manager, monkeypatch, pages)
        assert rows == [{"id": 1}, {"id": 7}, {"id": 2}]

    def test_resumes_from_saved_window_and_page(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager(SageHRResumeConfig(next_page=2, window_from="2024-03-01"))
        # Earlier windows and page 1 of the resumed window must never be fetched.
        pages = {"from=2024-03-01&page=2&to=2024-03-31": ([{"id": 2}], None)}
        rows = self._collect(manager, monkeypatch, pages)
        assert rows == [{"id": 2}]


class TestFanOutEndpoints:
    @staticmethod
    def _collect(
        manager: _FakeResumableManager,
        monkeypatch: Any,
        pages: Mapping[str, tuple[list[dict], int | None]],
        endpoint: str,
        requested: list[str] | None = None,
    ) -> list[dict]:
        def fake_fetch(session: Any, url: str, logger: Any) -> tuple[list[dict], int | None]:
            parsed = urlparse(url)
            key = parsed.path.removeprefix("/api") + ("?" + parsed.query if parsed.query else "")
            if requested is not None:
                requested.append(key)
            return pages[key]

        monkeypatch.setattr(sage_hr, "_fetch_page", fake_fetch)
        monkeypatch.setattr(sage_hr, "make_tracked_session", lambda **kwargs: MagicMock())

        rows: list[dict] = []
        for batch in get_rows(
            subdomain="acme",
            api_key="sage-key",
            endpoint=endpoint,
            logger=MagicMock(),
            resumable_source_manager=manager,  # type: ignore[arg-type]
        ):
            rows.extend(batch)
        return rows

    def test_walks_parent_and_child_pages_and_tags_rows_with_parent(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        pages = {
            "/recruitment/positions?page=1": ([{"id": 10}, {"id": 11}], 2),
            "/recruitment/positions?page=2": ([{"id": 12}], None),
            "/recruitment/positions/10/applicants?page=1": ([{"id": 1}], 2),
            "/recruitment/positions/10/applicants?page=2": ([{"id": 2}], None),
            "/recruitment/positions/11/applicants?page=1": ([], None),
            "/recruitment/positions/12/applicants?page=1": ([{"id": 1}], None),
        }
        rows = self._collect(manager, monkeypatch, pages, "recruitment_applicants")
        assert rows == [
            {"id": 1, "position_id": 10},
            {"id": 2, "position_id": 10},
            {"id": 1, "position_id": 12},
        ]
        assert [(s.parent_page, s.parent_index, s.parent_id, s.next_page) for s in manager.saved] == [
            (1, 0, 10, 2),
            (1, 1, 11, 1),
            (2, 0, None, 1),
        ]

    def test_unpaginated_child_is_fetched_once_per_parent_without_page_param(self, monkeypatch: Any) -> None:
        manager = _FakeResumableManager()
        requested: list[str] = []
        pages: dict[str, tuple[list[dict], int | None]] = {
            "/employees?page=1": ([{"id": 5}, {"id": 6}], None),
            "/employees/5/leave-management/balances": ([{"policy_id": 1, "used": 2, "available": 3}], None),
            "/employees/6/leave-management/balances": ([{"policy_id": 1, "used": 0, "available": None}], None),
        }
        rows = self._collect(manager, monkeypatch, pages, "leave_balances", requested)
        assert rows == [
            {"policy_id": 1, "used": 2, "available": 3, "employee_id": 5},
            {"policy_id": 1, "used": 0, "available": None, "employee_id": 6},
        ]
        assert requested == list(pages)

    @pytest.mark.parametrize(
        "parent_index, parent_id, first_child_key",
        [
            pytest.param(1, 21, "/recruitment/positions/21/applicants?page=3", id="saved_parent_at_saved_index"),
            pytest.param(2, 21, "/recruitment/positions/21/applicants?page=3", id="saved_parent_moved"),
            pytest.param(1, 99, "/recruitment/positions/21/applicants?page=1", id="saved_parent_gone"),
        ],
    )
    def test_resumes_from_saved_parent_and_child_page(
        self, parent_index: int, parent_id: int, first_child_key: str, monkeypatch: Any
    ) -> None:
        manager = _FakeResumableManager(
            SageHRResumeConfig(next_page=3, parent_page=2, parent_index=parent_index, parent_id=parent_id)
        )
        # Earlier parent pages, earlier parents on the page and earlier child pages must never be fetched.
        pages: dict[str, tuple[list[dict], int | None]] = {
            "/recruitment/positions?page=2": ([{"id": 20}, {"id": 21}, {"id": 22}], None),
            first_child_key: ([{"id": 7}], None),
            "/recruitment/positions/22/applicants?page=1": ([{"id": 8}], None),
        }
        rows = self._collect(manager, monkeypatch, pages, "recruitment_applicants")
        assert rows == [{"id": 7, "position_id": 21}, {"id": 8, "position_id": 22}]

    def test_derived_compensation_ids_are_stable_and_distinct(self, monkeypatch: Any) -> None:
        salary: dict[str, Any] = {
            "start_date": "2024-01-01",
            "end_date": None,
            "amount": 1000,
            "currency": "EUR",
            "category": "Salary",
        }
        bonus = {**salary, "amount": 200, "category": "Bonus"}
        pages: dict[str, tuple[list[dict], int | None]] = {
            "/employees?page=1": ([{"id": 5}, {"id": 6}], None),
            "/employees/5/compensations?page=1": ([salary, bonus, dict(bonus)], None),
            "/employees/6/compensations?page=1": ([salary], None),
        }
        first = self._collect(_FakeResumableManager(), monkeypatch, pages, "compensations")
        second = self._collect(_FakeResumableManager(), monkeypatch, pages, "compensations")

        assert [row["employee_id"] for row in first] == [5, 5, 5, 6]
        assert len({row["id"] for row in first}) == 4
        assert [row["id"] for row in first] == [row["id"] for row in second]

    def test_resumed_compensation_ids_match_an_uninterrupted_walk(self, monkeypatch: Any) -> None:
        salary: dict[str, Any] = {"start_date": "2024-01-01", "amount": 1000, "category": "Salary"}
        pages: dict[str, tuple[list[dict], int | None]] = {
            "/employees?page=1": ([{"id": 5}], None),
            "/employees/5/compensations?page=1": ([salary], 2),
            "/employees/5/compensations?page=2": ([dict(salary)], None),
        }
        uninterrupted = _FakeResumableManager()
        full_rows = self._collect(uninterrupted, monkeypatch, pages, "compensations")

        resumed_rows = self._collect(_FakeResumableManager(uninterrupted.saved[0]), monkeypatch, pages, "compensations")

        assert len({row["id"] for row in full_rows}) == 2
        assert [row["id"] for row in resumed_rows] == [full_rows[1]["id"]]


class _CommitTrackingManager(_FakeResumableManager):
    """Records the latest staged state and the rows yielded so far at each point the pipeline commits."""

    def __init__(self, rows: list[dict]) -> None:
        super().__init__()
        self._rows = rows
        self.committed: list[tuple[SageHRResumeConfig, int]] = []

    def commit(self) -> None:
        if self.saved:
            self.committed.append((self.saved[-1], len(self._rows)))

    def safe_point(self) -> None:
        self.commit()


class TestTwoLevelFanOut:
    ACTION = {"action": "moved_between_stages", "message": "Moved", "created_at": "2024-01-02T00:00:00Z"}
    PAGES: dict[str, tuple[list[dict], int | None]] = {
        "/recruitment/positions?page=1": ([{"id": 10}, {"id": 11}], 2),
        "/recruitment/positions?page=2": ([{"id": 12}], None),
        "/recruitment/positions/10/applicants?page=1": ([{"id": 1}], 2),
        "/recruitment/positions/10/applicants?page=2": ([{"id": 2}], None),
        "/recruitment/positions/11/applicants?page=1": ([], None),
        "/recruitment/positions/12/applicants?page=1": ([{"id": 1}, {"id": 3}, {"id": 5}, {"id": 4}], None),
        # Actions come newest first. A new action between the two requests pushes ACTION onto page 2 again.
        "/recruitment/applicants/1/actions?page=1": ([{**ACTION, "message": "Moved again"}, ACTION], 2),
        "/recruitment/applicants/1/actions?page=2": ([dict(ACTION), {**ACTION, "action": "applicant_created"}], None),
        "/recruitment/applicants/2/actions?page=1": ([{**ACTION, "action": "document_created"}], None),
        "/recruitment/applicants/3/actions?page=1": ([{**ACTION, "action": "applicant_created"}], None),
        "/recruitment/applicants/5/actions?page=1": ([], None),
        # The walk ends on a page with rows, so the final batch needs its own end-of-walk cursor.
        "/recruitment/applicants/4/actions?page=1": ([{**ACTION, "action": "document_created"}], None),
    }

    @staticmethod
    def _walk(
        manager: _FakeResumableManager,
        monkeypatch: Any,
        rows: list[dict] | None = None,
        requested: list[str] | None = None,
    ) -> list[dict]:
        def fake_fetch(session: Any, url: str, logger: Any) -> tuple[list[dict], int | None]:
            parsed = urlparse(url)
            key = parsed.path.removeprefix("/api") + "?" + parsed.query
            if requested is not None:
                requested.append(key)
            return TestTwoLevelFanOut.PAGES[key]

        monkeypatch.setattr(sage_hr, "_fetch_page", fake_fetch)
        monkeypatch.setattr(sage_hr, "make_tracked_session", lambda **kwargs: MagicMock())

        rows = [] if rows is None else rows
        for batch in get_rows(
            subdomain="acme",
            api_key="sage-key",
            endpoint="recruitment_applicant_actions",
            logger=MagicMock(),
            resumable_source_manager=manager,  # type: ignore[arg-type]
        ):
            rows.extend(batch)
            if isinstance(manager, _CommitTrackingManager):
                manager.commit()
        return rows

    def test_walks_positions_applicants_and_actions(self, monkeypatch: Any) -> None:
        requested: list[str] = []
        rows = self._walk(_FakeResumableManager(), monkeypatch, requested=requested)

        assert [(row["position_id"], row["applicant_id"], row["message"], row["action"]) for row in rows] == [
            (10, 1, "Moved again", "moved_between_stages"),
            (10, 1, "Moved", "moved_between_stages"),
            (10, 1, "Moved", "applicant_created"),
            (10, 2, "Moved", "document_created"),
            (12, 1, "Moved again", "moved_between_stages"),
            (12, 1, "Moved", "moved_between_stages"),
            (12, 1, "Moved", "applicant_created"),
            (12, 3, "Moved", "applicant_created"),
            (12, 4, "Moved", "document_created"),
        ]
        # The same applicant under another position keeps the same derived ids, so the position is part of the key.
        assert len({(row["position_id"], row["applicant_id"], row["id"]) for row in rows}) == 9
        assert set(requested) == set(self.PAGES)

    def test_resuming_from_any_staged_state_reads_exactly_the_remaining_rows(self, monkeypatch: Any) -> None:
        full_rows: list[dict] = []
        manager = _CommitTrackingManager(full_rows)
        self._walk(manager, monkeypatch, rows=full_rows)

        assert manager.committed
        for state, committed_rows in manager.committed:
            resumed = self._walk(_FakeResumableManager(state), monkeypatch)
            assert resumed == full_rows[committed_rows:], state

    @pytest.mark.parametrize(
        "outer_index, outer_id, first_applicants_key",
        [
            pytest.param(1, 12, "/recruitment/positions/12/applicants?page=1", id="saved_position_moved"),
            pytest.param(0, 99, "/recruitment/positions/12/applicants?page=1", id="saved_position_gone"),
        ],
    )
    def test_resume_finds_the_saved_position_by_id(
        self, outer_index: int, outer_id: int, first_applicants_key: str, monkeypatch: Any
    ) -> None:
        state = SageHRResumeConfig(
            outer_page=2, outer_index=outer_index, outer_id=outer_id, parent_page=1, parent_index=1, parent_id=3
        )
        requested: list[str] = []
        rows = self._walk(_FakeResumableManager(state), monkeypatch, requested=requested)

        assert requested[:2] == ["/recruitment/positions?page=2", first_applicants_key]
        if outer_id == 12:
            # The saved applicant state applies, so applicant 1 on that page is skipped.
            assert [row["applicant_id"] for row in rows] == [3, 4]
        else:
            assert [row["applicant_id"] for row in rows] == [1, 1, 1, 3, 4]


class TestCheckAccess:
    def _patch_session(self, monkeypatch: Any, response: Any) -> MagicMock:
        session = MagicMock()
        if isinstance(response, Exception):
            session.get.side_effect = response
        else:
            session.get.return_value = response
        monkeypatch.setattr(sage_hr, "make_tracked_session", lambda **kwargs: session)
        return session

    @pytest.mark.parametrize(
        "status, expected_status, expected_message",
        [
            (200, 200, None),
            (401, 401, None),
            (403, 403, None),
            (404, 404, "Sage HR company subdomain not found. Use the subdomain from your Sage HR URL."),
            (500, 500, "Sage HR returned HTTP 500"),
        ],
    )
    def test_status_mapping(
        self, status: int, expected_status: int, expected_message: str | None, monkeypatch: Any
    ) -> None:
        response = MagicMock()
        response.status_code = status
        response.ok = status < 400
        self._patch_session(monkeypatch, response)
        assert check_access("acme", "sage-key") == (expected_status, expected_message)

    def test_connection_error_maps_to_zero(self, monkeypatch: Any) -> None:
        self._patch_session(monkeypatch, requests.ConnectionError("boom"))
        status, message = check_access("acme", "sage-key")
        assert status == 0
        assert message is not None and "Could not connect" in message

    def test_invalid_subdomain_fails_without_network(self, monkeypatch: Any) -> None:
        session = self._patch_session(monkeypatch, MagicMock())
        status, message = check_access("evil.com/#", "sage-key")
        assert status == 0
        assert message is not None and "Invalid Sage HR company subdomain" in message
        session.get.assert_not_called()

    @pytest.mark.parametrize(
        "status, expected_valid, expected_message",
        [
            (200, True, None),
            (
                401,
                False,
                "Invalid Sage HR API key. Make sure API access is enabled under Settings → Integrations → API.",
            ),
            (
                403,
                False,
                "Your Sage HR API key does not have access to this data. Check that API access is enabled under Settings → Integrations → API.",
            ),
            (500, False, "Sage HR returned HTTP 500"),
        ],
    )
    def test_validate_credentials(
        self, status: int, expected_valid: bool, expected_message: str | None, monkeypatch: Any
    ) -> None:
        response = MagicMock()
        response.status_code = status
        response.ok = status < 400
        self._patch_session(monkeypatch, response)
        assert validate_credentials("acme", "sage-key") == (expected_valid, expected_message)


class TestSageHRSourceResponse:
    @parameterized.expand([(e,) for e in ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        response = sage_hr_source(
            subdomain="acme",
            api_key="sage-key",
            endpoint=endpoint,
            logger=MagicMock(),
            resumable_source_manager=MagicMock(),
        )
        assert response.name == endpoint
        assert response.primary_keys == SAGE_HR_ENDPOINTS[endpoint].primary_keys
        # No stable creation timestamp is guaranteed across every object, so we don't partition.
        assert response.partition_mode is None
