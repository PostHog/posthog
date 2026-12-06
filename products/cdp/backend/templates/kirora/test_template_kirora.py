import pytest

from products.cdp.backend.templates.helpers import BaseHogFunctionTemplateTest
from products.cdp.backend.templates.kirora.template_kirora import (
    template as template_kirora,
    template_send_event as template_kirora_send_event,
)

from common.hogvm.python.utils import UncaughtHogVMException

EVENT = {
    "uuid": "0191d0b6-6a3c-7b3e-9d2a-2f5c1e8b4a10",
    "event": "Subscription Started",
    "distinct_id": "user-42",
    "timestamp": "2026-12-05T10:00:00Z",
    "properties": {"plan": "growth", "$browser": "Chrome"},
}

HEADERS = {
    "Content-Type": "application/json",
    "Authorization": "Bearer kirora_test_key",
}

IDENTIFY_URL = "https://api.kirora.io/segment/v1/identify"
TRACK_URL = "https://api.kirora.io/segment/v1/track"


class TestTemplateKirora(BaseHogFunctionTemplateTest):
    template = template_kirora

    def _inputs(self, **kwargs):
        inputs = {
            "apiKey": "kirora_test_key",
            "userId": "user-42",
            "email": "max@posthog.com",
            "include_all_properties": False,
            "properties": {"firstName": "Max", "lastName": "AI"},
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.run_function(
            inputs=self._inputs(),
            globals={"event": EVENT, "person": {"properties": {"company": "PostHog"}}},
        )

        assert self.get_mock_fetch_calls()[0] == (
            IDENTIFY_URL,
            {
                "method": "POST",
                "headers": HEADERS,
                "body": {
                    "type": "identify",
                    "messageId": EVENT["uuid"],
                    "timestamp": EVENT["timestamp"],
                    "traits": {"firstName": "Max", "lastName": "AI", "email": "max@posthog.com"},
                    "userId": "user-42",
                },
            },
        )

    def test_mapping_overrides_included_properties(self):
        self.run_function(
            inputs=self._inputs(include_all_properties=True, properties={"company": "Kirora"}),
            globals={
                "event": EVENT,
                "person": {"properties": {"company": "PostHog", "plan": "pro", "$initial_os": "Mac OS X"}},
            },
        )

        assert self.get_mock_fetch_calls()[0][1]["body"]["traits"] == {
            "company": "Kirora",
            "plan": "pro",
            "email": "max@posthog.com",
        }

    def test_email_alone_is_enough(self):
        self.run_function(
            inputs=self._inputs(userId=""),
            globals={"event": EVENT, "person": {"properties": {}}},
        )

        body = self.get_mock_fetch_calls()[0][1]["body"]
        assert "userId" not in body
        assert body["traits"]["email"] == "max@posthog.com"

    def test_skips_without_user_id_or_email(self):
        self.run_function(
            inputs=self._inputs(userId="", email=""),
            globals={"event": EVENT, "person": {"properties": {}}},
        )

        assert not self.get_mock_fetch_calls()
        assert self.get_mock_print_calls() == [("No user ID or email set. Skipping...",)]

    def test_refused_call_is_an_error(self):
        self.fetch_responses = {
            IDENTIFY_URL: {
                "status": 200,
                "body": {
                    "data": {
                        "accepted": 0,
                        "skipped": [],
                        "refused": [{"index": 0, "code": "VALIDATION_ERROR", "message": "Invalid email"}],
                    }
                },
            }
        }

        with pytest.raises(UncaughtHogVMException) as error:
            self.run_function(
                inputs=self._inputs(),
                globals={"event": EVENT, "person": {"properties": {}}},
            )

        assert "Kirora refused the call (VALIDATION_ERROR): Invalid email" in str(error.value)

    def test_http_error_is_an_error(self):
        self.fetch_responses = {IDENTIFY_URL: {"status": 401, "body": {"error": {"code": "UNAUTHORIZED"}}}}

        with pytest.raises(UncaughtHogVMException) as error:
            self.run_function(
                inputs=self._inputs(),
                globals={"event": EVENT, "person": {"properties": {}}},
            )

        assert "status 401" in str(error.value)

    def test_skipped_call_is_logged(self):
        self.fetch_responses = {
            IDENTIFY_URL: {
                "status": 200,
                "body": {"data": {"accepted": 0, "skipped": [{"index": 0, "reason": "anonymous"}], "refused": []}},
            }
        }

        self.run_function(
            inputs=self._inputs(),
            globals={"event": EVENT, "person": {"properties": {}}},
        )

        assert self.get_mock_print_calls() == [("Kirora skipped the call: anonymous",)]


class TestTemplateKiroraEvent(BaseHogFunctionTemplateTest):
    template = template_kirora_send_event

    def _inputs(self, **kwargs):
        inputs = {
            "apiKey": "kirora_test_key",
            "userId": "user-42",
            "email": "max@posthog.com",
            "include_all_properties": False,
            "properties": {"plan": "growth"},
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.run_function(inputs=self._inputs(), globals={"event": EVENT})

        assert self.get_mock_fetch_calls()[0] == (
            TRACK_URL,
            {
                "method": "POST",
                "headers": HEADERS,
                "body": {
                    "type": "track",
                    "messageId": EVENT["uuid"],
                    "timestamp": EVENT["timestamp"],
                    "properties": {"plan": "growth"},
                    "event": "Subscription Started",
                    "userId": "user-42",
                    "context": {"traits": {"email": "max@posthog.com"}},
                },
            },
        )

    def test_include_all_properties_leaves_out_posthog_properties(self):
        self.run_function(
            inputs=self._inputs(include_all_properties=True, properties={}, email=""),
            globals={"event": EVENT},
        )

        body = self.get_mock_fetch_calls()[0][1]["body"]
        assert body["properties"] == {"plan": "growth"}
        assert "context" not in body

    def test_pageview_is_a_page_call(self):
        self.run_function(
            inputs=self._inputs(properties={"url": "https://posthog.com/pricing"}),
            globals={"event": {**EVENT, "event": "$pageview"}},
        )

        url, request = self.get_mock_fetch_calls()[0]
        assert url == "https://api.kirora.io/segment/v1/page"
        assert request["body"]["type"] == "page"
        assert "event" not in request["body"]
        assert request["body"]["properties"] == {"url": "https://posthog.com/pricing"}

    def test_skips_other_posthog_events(self):
        self.run_function(inputs=self._inputs(), globals={"event": {**EVENT, "event": "$autocapture"}})

        assert not self.get_mock_fetch_calls()
        assert self.get_mock_print_calls() == [("$autocapture is a PostHog event. Skipping...",)]

    def test_refused_call_is_an_error(self):
        self.fetch_responses = {
            TRACK_URL: {
                "status": 200,
                "body": {
                    "data": {
                        "accepted": 0,
                        "skipped": [],
                        "refused": [{"index": 0, "code": "PAYLOAD_TOO_LARGE", "message": "Properties over 16 KB"}],
                    }
                },
            }
        }

        with pytest.raises(UncaughtHogVMException) as error:
            self.run_function(inputs=self._inputs(), globals={"event": EVENT})

        assert "Kirora refused the call (PAYLOAD_TOO_LARGE)" in str(error.value)

    def test_skips_without_user_id_or_email(self):
        self.run_function(inputs=self._inputs(userId="", email=""), globals={"event": EVENT})

        assert not self.get_mock_fetch_calls()
        assert self.get_mock_print_calls() == [("No user ID or email set. Skipping...",)]
