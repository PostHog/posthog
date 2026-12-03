from django.test import SimpleTestCase

import requests
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.notion.transport import NOTION_API_URL, notion_request, notion_retry_after_seconds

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
        "scope": "",
        "method": "GET",
        "endpoint": "/v1/blocks/{id}/children",
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


class TestNotionTransport(SimpleTestCase):
    @parameterized.expand([("ok", 200, {}), ("rate_limited", 429, {"Retry-After": "30"})])
    def test_request_reaches_notion_and_records_on_the_shared_family(
        self, _name: str, status: int, headers: dict[str, str]
    ) -> None:
        before = _request_count(str(status))
        with responses.RequestsMock() as notion:
            notion.add(
                responses.GET,
                f"{NOTION_API_URL}/v1/blocks/{_BLOCK_ID}/children",
                status=status,
                headers=headers,
                json={"object": "list", "results": []},
            )

            response = notion_request(
                "GET",
                f"/v1/blocks/{_BLOCK_ID}/children",
                token=_TOKEN,
                notion_version="2026-03-11",
                source="test",
                params={"page_size": 100},
            )

            sent = notion.calls[0].request
        assert sent.headers["Authorization"] == f"Bearer {_TOKEN}"
        assert sent.headers["Notion-Version"] == "2026-03-11"
        assert sent.url == f"{NOTION_API_URL}/v1/blocks/{_BLOCK_ID}/children?page_size=100"
        assert response.status_code == status
        assert _request_count(str(status)) == before + 1
        assert not any(_TOKEN in value or _BLOCK_ID in value for value in _notion_label_values())

    @parameterized.expand(
        [
            ("seconds", "30", 30),
            ("missing", None, None),
            ("http_date", "Wed, 21 Oct 2026 07:28:00 GMT", None),
            ("negative", "-5", None),
        ]
    )
    def test_retry_after_reads_whole_seconds_only(self, _name: str, header: str | None, expected: int | None) -> None:
        response = requests.Response()
        response.status_code = 429
        if header is not None:
            response.headers["Retry-After"] = header

        assert notion_retry_after_seconds(response) == expected
