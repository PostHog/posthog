import uuid

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import requests
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.limiter.policies import Priority, resolve_policy
from posthog.egress.notion.limiter import notion_connection_key
from posthog.egress.notion.transport import (
    NOTION_API_URL,
    TOKEN_CHECK_SCOPE,
    NotionEgressBudgetExhausted,
    notion_request,
    notion_retry_after_seconds,
)
from posthog.egress.observability.observability import scope_fingerprint

_TOKEN = "ntn_secret_token_value"
_BLOCK_ID = "59833787-2cf9-4fdf-8782-e53db20768a5"


def _notion_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "notion"
        for value in sample.labels.values()
    ]


def _request_count(status_code: str) -> float:
    labels = {
        "domain": "notion",
        "scope": scope_fingerprint(_TOKEN),
        "method": "GET",
        "endpoint": "/v1/blocks/{id}/children",
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


def _children_path(block_id: str) -> str:
    return f"/v1/blocks/{block_id}/children"


def _check_token(token: str) -> requests.Response:
    return notion_request(
        "GET",
        "/v1/users/me",
        token=token,
        notion_version="2026-03-11",
        source="test",
        priority=Priority.NORMAL,
        timeout=5,
        token_check=True,
    )


def _get_children(token: str, block_id: str = _BLOCK_ID) -> requests.Response:
    return notion_request(
        "GET",
        _children_path(block_id),
        token=token,
        notion_version="2026-03-11",
        source="test",
        priority=Priority.BATCH,
        timeout=5,
        params={"page_size": 100},
    )


class TestNotionTransport(SimpleTestCase):
    @parameterized.expand(
        [
            ("ok", _BLOCK_ID, 200, {}),
            ("rate_limited", _BLOCK_ID, 429, {"Retry-After": "30"}),
            ("id_not_shaped_like_a_uuid", "page-1", 200, {}),
            # The fake knows no other URL, so following the redirect would raise.
            ("redirect_is_not_followed", _BLOCK_ID, 307, {"Location": "https://example.com/elsewhere"}),
        ]
    )
    def test_request_reaches_notion_and_records_on_the_shared_family(
        self, _name: str, block_id: str, status: int, headers: dict[str, str]
    ) -> None:
        before = _request_count(str(status))
        with responses.RequestsMock() as notion:
            notion.add(
                responses.GET,
                f"{NOTION_API_URL}{_children_path(block_id)}",
                status=status,
                headers=headers,
                json={"object": "list", "results": []},
            )

            response = _get_children(_TOKEN, block_id)

            sent = notion.calls[0].request
        assert sent.headers["Authorization"] == f"Bearer {_TOKEN}"
        assert sent.headers["Notion-Version"] == "2026-03-11"
        assert sent.url == f"{NOTION_API_URL}{_children_path(block_id)}?page_size=100"
        assert response.status_code == status
        assert _request_count(str(status)) == before + 1
        assert not any(_TOKEN in value or block_id in value for value in _notion_label_values())

    @parameterized.expand(
        [("relative", "v1/search"), ("other_host", "@example.com/v1/search"), ("no_version", "/search")]
    )
    def test_path_outside_the_versioned_api_is_refused_before_sending(self, _name: str, path: str) -> None:
        with responses.RequestsMock() as notion, self.assertRaises(ValueError):
            notion_request(
                "GET",
                path,
                token=_TOKEN,
                notion_version="2026-03-11",
                source="test",
                priority=Priority.BATCH,
                timeout=5,
            )

        assert len(notion.calls) == 0

    @override_settings(NOTION_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_spent_connection_budget_sheds_the_next_call_for_that_token_only(self) -> None:
        # Fresh tokens key fresh budgets, so counters left in the shared test Redis do not leak in.
        token = f"ntn_{uuid.uuid4().hex}"
        other_token = f"ntn_{uuid.uuid4().hex}"
        with responses.RequestsMock() as notion:
            notion.add(responses.GET, f"{NOTION_API_URL}{_children_path(_BLOCK_ID)}", json={"results": []})

            _get_children(token)
            with self.assertRaises(NotionEgressBudgetExhausted):
                _get_children(token)
            _get_children(other_token)

            assert len(notion.calls) == 2

    def test_token_checks_share_one_fixed_scope_for_the_gate_and_the_label(self) -> None:
        token = f"ntn_{uuid.uuid4().hex}"
        with (
            responses.RequestsMock() as notion,
            patch("posthog.egress.notion.transport.consume_notion_sync", side_effect=[True, False]) as consume,
        ):
            notion.add(responses.GET, f"{NOTION_API_URL}/v1/users/me", status=401, json={"object": "error"})

            _check_token(token)
            with self.assertRaises(NotionEgressBudgetExhausted):
                _check_token(f"ntn_{uuid.uuid4().hex}")

            assert len(notion.calls) == 1
        assert [call.args[0] for call in consume.call_args_list] == [TOKEN_CHECK_SCOPE, TOKEN_CHECK_SCOPE]
        assert TOKEN_CHECK_SCOPE in _notion_label_values()
        assert scope_fingerprint(token) not in _notion_label_values()

    @override_settings(NOTION_EGRESS_PER_MINUTE_BUDGET=7)
    def test_budget_comes_from_the_setting_it_is_named_after(self) -> None:
        assert resolve_policy(notion_connection_key("scope")).limits == ((7, 60.0),)

    @parameterized.expand(
        [
            ("seconds", "30", 30),
            ("padded", " 30 ", 30),
            ("missing", None, None),
            ("http_date", "Wed, 21 Oct 2026 07:28:00 GMT", None),
            ("negative", "-5", None),
            ("non_ascii_digit", "²", None),
        ]
    )
    def test_retry_after_reads_whole_seconds_only(self, _name: str, header: str | None, expected: int | None) -> None:
        response = requests.Response()
        response.status_code = 429
        if header is not None:
            response.headers["Retry-After"] = header

        assert notion_retry_after_seconds(response) == expected
