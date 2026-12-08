from typing import Any

import pytest
from unittest.mock import patch

import responses
from prometheus_client import REGISTRY
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from slack_sdk.http_retry.request import HttpRequest
from slack_sdk.http_retry.response import HttpResponse
from slack_sdk.http_retry.state import RetryState

from posthog.egress.slack.async_client import SlackAsyncObservabilityHandler
from posthog.egress.slack.client import SlackWebClient
from posthog.egress.slack.transport import SlackFileRefusal, SlackFileRequestRefused, slack_file_request


class ImmediateRateLimitRetryHandler(RateLimitErrorRetryHandler):
    def prepare_for_next_attempt(
        self,
        *,
        state: RetryState,
        request: HttpRequest,
        response: HttpResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        state.next_attempt_requested = True
        state.increment_current_attempt()


def _request_count(status_code: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "slack_api_requests_total",
            {
                "workspace_id": "T123",
                "method": "POST",
                "endpoint": "conversations.history",
                "status_code": status_code,
                "source": "test",
            },
        )
        or 0
    )


def test_slack_web_client_records_each_retry_attempt() -> None:
    client = SlackWebClient(token="xoxb-test", source="test", workspace_id="T123", app_id="posthog")
    client.retry_handlers.append(ImmediateRateLimitRetryHandler(max_retry_count=1))
    responses: list[dict[str, Any]] = [
        {
            "status": 429,
            "headers": {"Retry-After": ["30"]},
            "body": '{"ok": false, "error": "ratelimited"}',
        },
        {"status": 200, "headers": {}, "body": '{"ok": true}'},
    ]
    success_before = _request_count("200")
    rate_limited_before = _request_count("429")

    with patch.object(client, "_perform_urllib_http_request_internal", side_effect=responses):
        assert client.conversations_history(channel="C123")["ok"] is True

    assert _request_count("200") == success_before + 1
    assert _request_count("429") == rate_limited_before + 1
    assert (
        REGISTRY.get_sample_value(
            "slack_api_rate_limit_reset_timestamp_seconds",
            {"workspace_id": "T123", "resource": "posthog:conversations.history"},
        )
        is not None
    )


@pytest.mark.asyncio
async def test_async_slack_client_normalizes_external_upload_ticket() -> None:
    handler = SlackAsyncObservabilityHandler(source="test", workspace_id="T123", app_id="posthog")
    request = HttpRequest(
        method="POST",
        url="https://files.slack.com/upload/v1/unique-secret-ticket",
        headers={},
    )
    response = HttpResponse(status_code=200, headers={}, body={})

    with patch("posthog.egress.slack.observability.record_slack_api_response") as record_response:
        assert await handler.can_retry_async(state=RetryState(), request=request, response=response) is False

    assert record_response.call_args.kwargs["endpoint"] == "files.uploadExternal.data"


_FILE_URL = "https://files.slack.com/files-pri/T1-F1/download/report.pdf"


@pytest.mark.parametrize(
    "location, expected_refusal",
    [
        pytest.param("https://files-edge.slack-edge.com/report.pdf", None, id="slack_file_host"),
        pytest.param("https://files.slack.com/files-pri/T1-F1/api/report.pdf", None, id="api_deeper_in_file_path"),
        pytest.param(
            "https://slack.com/api/conversations.history?channel=C1", SlackFileRefusal.HOST, id="web_api_on_redirect"
        ),
        pytest.param("https://attacker.example.com/collect", SlackFileRefusal.HOST, id="other_host"),
        pytest.param("http://files.slack.com/report.pdf", SlackFileRefusal.HOST, id="plain_http"),
        pytest.param(
            "https://outside.invalid\\@files.slack.com/file", SlackFileRefusal.HOST, id="parser_mismatch_on_redirect"
        ),
    ],
)
def test_slack_file_request_follows_redirects_only_to_slack_file_hosts(
    location: str, expected_refusal: SlackFileRefusal | None
) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as slack:
        slack.get(_FILE_URL, status=302, headers={"Location": location})
        slack.get(location, status=200, body=b"file bytes")
        if expected_refusal is None:
            response = slack_file_request(_FILE_URL, source="test", endpoint="files.download", timeout=1.0)
            assert response.content == b"file bytes"
        else:
            with pytest.raises(SlackFileRequestRefused) as refused:
                slack_file_request(_FILE_URL, source="test", endpoint="files.download", timeout=1.0)
            assert refused.value.reason is expected_refusal

        expected_urls = [_FILE_URL, location] if expected_refusal is None else [_FILE_URL]
        assert [call.request.url for call in slack.calls] == expected_urls


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://outside.invalid\\@files.slack.com/file", id="backslash_before_userinfo"),
        pytest.param("https://user:secret@files.slack.com/file", id="userinfo"),
        pytest.param("https://files.slack.com@outside.invalid/file", id="slack_host_as_userinfo"),
        pytest.param("https://files.slack.com:8443/file", id="non_default_port"),
        pytest.param("https://slack.com/api/conversations.history", id="web_api"),
        pytest.param("https://slack.com/api", id="web_api_root"),
        pytest.param("https://files.slack.com/api/files.info", id="web_api_on_slack_subdomain"),
        pytest.param("https://slack.com/API/conversations.history", id="web_api_upper_case"),
        pytest.param("https://slack.com//api/conversations.history", id="web_api_double_slash"),
        pytest.param("https://slack.com/./api/conversations.history", id="web_api_dot_segment"),
        pytest.param("https://slack.com/%61pi/conversations.history", id="web_api_encoded_letter"),
        pytest.param("https://slack.com/files/%2E%2E/api/conversations.history", id="encoded_dot_segment"),
        pytest.param("https://slack.com/files%2F..%2Fapi/conversations.history", id="encoded_slash"),
        pytest.param("https://slack.com/api;x/conversations.history", id="web_api_with_params"),
        pytest.param("https://slack.com/api%3Bx/conversations.history", id="web_api_with_encoded_params"),
        pytest.param("https://slack.com/files/..;x/api/conversations.history", id="dot_segment_with_params"),
        pytest.param("https://slack.com/files-pri//../api/conversations.history", id="dot_segment_after_empty_segment"),
        pytest.param("https://slack.com/;x/api/conversations.history", id="params_only_first_segment"),
        pytest.param("https://slack.com/files/..%3Bx/api/conversations.history", id="encoded_params_on_dot_segment"),
        pytest.param("https://slack.com/files-pri/x#/../../api/conversations.history#f", id="fragment"),
        pytest.param("https://[2001:db8::1%25.slack.com]/files-pri/T-F/a.png", id="ipv6_zone_id_host"),
        pytest.param("https://outside.example%2f.slack.com/files-pri/T-F/a.png", id="escaped_host"),
    ],
)
def test_slack_file_request_refuses_a_url_that_is_not_a_slack_file(url: str) -> None:
    with patch("requests.Session.send") as send, pytest.raises(SlackFileRequestRefused) as refused:
        slack_file_request(url, source="test", endpoint="files.download", timeout=1.0, headers={"Authorization": "x"})

    assert refused.value.reason is SlackFileRefusal.HOST
    send.assert_not_called()
