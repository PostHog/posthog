import pytest

from parameterized import parameterized

from products.cdp.backend.templates.helpers import BaseHogFunctionTemplateTest
from products.cdp.backend.templates.intercom.template_intercom import (
    template as template_intercom,
    template_send_event as template_intercom_event,
)

from common.hogvm.python.utils import UncaughtHogVMException


class TestTemplateIntercom(BaseHogFunctionTemplateTest):
    template = template_intercom

    def create_inputs(self, **kwargs):
        inputs = {
            "oauth": {
                "access_token": "ACCESS_TOKEN",
                "app.region": "US",
            },
            "email": "max@posthog.com",
            "include_all_properties": False,
            "properties": {
                "name": "Max AI",
                "phone": "+1234567890",
                "last_seen_at": "1234567890",
            },
            "customProperties": {},
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.mock_fetch_response = lambda url, options: {  # type: ignore
            "status": 200,
            "body": {"total_count": 0},
        }

        self.run_function(
            inputs=self.create_inputs(),
            globals={
                "person": {"properties": {"$geoip_country_name": "United States", "plan": "pay-as-you-go"}},
            },
        )

        assert self.get_mock_fetch_calls()[0] == (
            "https://api.intercom.io/contacts/search",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {"query": {"field": "email", "operator": "=", "value": "max@posthog.com"}},
            },
        )

        assert self.get_mock_fetch_calls()[1] == (
            "https://api.intercom.io/contacts",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "email": "max@posthog.com",
                    "custom_attributes": {},
                    "name": "Max AI",
                    "phone": "+1234567890",
                    "last_seen_at": "1234567890",
                },
            },
        )

    def test_body_includes_all_properties_if_set(self):
        self.mock_fetch_response = lambda url, options: {  # type: ignore
            "status": 200,
            "body": {"total_count": 1, "data": [{"id": "123"}]},
        }

        self.run_function(
            inputs=self.create_inputs(
                include_all_properties=False, customProperties={"custom_property": "custom_value"}
            ),
            globals={
                "person": {"properties": {"plan": "pay-as-you-go", "company": "PostHog"}},
            },
        )

        res = self.get_mock_fetch_calls()[1]
        res[1]["body"]["last_seen_at"] = "1234567890"

        assert res == (
            "https://api.intercom.io/contacts/123",
            {
                "method": "PUT",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "email": "max@posthog.com",
                    "custom_attributes": {
                        "custom_property": "custom_value",
                    },
                    "name": "Max AI",
                    "phone": "+1234567890",
                    "last_seen_at": "1234567890",
                },
            },
        )

        self.run_function(
            inputs=self.create_inputs(include_all_properties=True),
            globals={
                "person": {"properties": {"plan": "pay-as-you-go", "company": "PostHog"}},
            },
        )

        res = self.get_mock_fetch_calls()[1]
        res[1]["body"]["last_seen_at"] = "1234567890"

        assert self.get_mock_fetch_calls()[1] == (
            "https://api.intercom.io/contacts/123",
            {
                "method": "PUT",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "email": "max@posthog.com",
                    "custom_attributes": {},
                    "name": "Max AI",
                    "phone": "+1234567890",
                    "last_seen_at": "1234567890",
                    "plan": "pay-as-you-go",
                    "company": "PostHog",
                },
            },
        )

    def test_function_requires_identifier(self):
        self.run_function(inputs=self.create_inputs(email=""))

        assert not self.get_mock_fetch_calls()
        assert self.get_mock_print_calls() == [("No email set. Skipping...",)]

    def test_function_errors_on_bad_status(self):
        self.fetch_responses = {
            "https://api.intercom.io/contacts/search": {
                "status": 200,
                "body": {"total_count": 0},
            },
            "https://api.intercom.io/contacts": {
                "status": 400,
                "body": {"error": "error"},
            },
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "Error from intercom api (status 400): {'error': 'error'}"

        self.fetch_responses = {
            "https://api.intercom.io/contacts/search": {
                "status": 400,
                "body": {"error": "error"},
            },
            "https://api.intercom.io/contacts": {
                "status": 200,
                "body": {"ok": True},
            },
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "Error from intercom api (status 400): {'error': 'error'}"

    def test_function_errors_on_multiple_contacts(self):
        self.mock_fetch_response = lambda *args: {  # type: ignore
            "status": 200,
            "body": {"total_count": 2},
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "Found multiple contacts with the same email address. Skipping..."

    def mock_conflicting_create(self, conflict_message, contact_response=None, update_response=None):
        responses = {
            ("POST", "https://api.intercom.io/contacts/search"): {"status": 200, "body": {"total_count": 0}},
            ("POST", "https://api.intercom.io/contacts"): {
                "status": 409,
                "body": {"type": "error.list", "errors": [{"code": "conflict", "message": conflict_message}]},
            },
            ("GET", "https://api.intercom.io/contacts/abc123"): contact_response,
            ("PUT", "https://api.intercom.io/contacts/abc123"): update_response,
        }
        self.mock_fetch_response = lambda url, options: responses[(options["method"], url)]  # type: ignore

    def test_function_updates_contact_when_create_conflicts(self):
        self.mock_conflicting_create(
            "A contact matching those details already exists with id=abc123",
            contact_response={"status": 200, "body": {"id": "abc123", "email": "Max@PostHog.com"}},
            update_response={"status": 200, "body": {"id": "abc123"}},
        )

        self.run_function(inputs=self.create_inputs())

        calls = self.get_mock_fetch_calls()
        assert len(calls) == 4
        assert calls[3] == (
            "https://api.intercom.io/contacts/abc123",
            {
                "method": "PUT",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": calls[1][1]["body"],
            },
        )

    @parameterized.expand(
        [
            (
                "update_after_conflict_fails",
                {},
                "A contact matching those details already exists with id=abc123",
                {"status": 200, "body": {"id": "abc123", "email": "max@posthog.com"}},
                {"status": 500, "body": {"error": "update failed"}},
                "Error from intercom api (status 500): {'error': 'update failed'}",
            ),
            (
                "conflicting_contact_has_another_email",
                {},
                "A contact matching those details already exists with id=abc123",
                {"status": 200, "body": {"id": "abc123", "email": "someone-else@example.com"}},
                None,
                "Error from intercom api (status 409): {'type': 'error.list', 'errors': [{'code': 'conflict', 'message': 'A contact matching those details already exists with id=abc123'}]}",
            ),
            (
                "mapped_email_differs_from_conflicting_contact",
                {"properties": {"email": "someone-else@example.com"}},
                "A contact matching those details already exists with id=abc123",
                {"status": 200, "body": {"id": "abc123", "email": "max@posthog.com"}},
                None,
                "Error from intercom api (status 409): {'type': 'error.list', 'errors': [{'code': 'conflict', 'message': 'A contact matching those details already exists with id=abc123'}]}",
            ),
            (
                "conflicting_contact_matches_mapped_email_but_not_lookup_email",
                {"properties": {"email": "someone-else@example.com"}},
                "A contact matching those details already exists with id=abc123",
                {"status": 200, "body": {"id": "abc123", "email": "someone-else@example.com"}},
                None,
                "Error from intercom api (status 409): {'type': 'error.list', 'errors': [{'code': 'conflict', 'message': 'A contact matching those details already exists with id=abc123'}]}",
            ),
            (
                "conflict_id_with_extra_path",
                {},
                "A contact matching those details already exists with id=abc123/tags",
                None,
                None,
                "Error from intercom api (status 409): {'type': 'error.list', 'errors': [{'code': 'conflict', 'message': 'A contact matching those details already exists with id=abc123/tags'}]}",
            ),
            (
                "conflict_without_contact_id",
                {},
                "Something else conflicted",
                None,
                None,
                "Error from intercom api (status 409): {'type': 'error.list', 'errors': [{'code': 'conflict', 'message': 'Something else conflicted'}]}",
            ),
        ]
    )
    def test_function_errors_when_conflict_cannot_be_resolved(
        self, _name, input_overrides, conflict_message, contact_response, update_response, message
    ):
        self.mock_conflicting_create(conflict_message, contact_response, update_response)

        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs(**input_overrides))
        assert e.value.message == message


class TestTemplateIntercomEvent(BaseHogFunctionTemplateTest):
    template = template_intercom_event

    def create_inputs(self, **kwargs):
        inputs = {
            "oauth": {
                "access_token": "ACCESS_TOKEN",
                "app.region": "US",
            },
            "email": "max@posthog.com",
            "eventName": "purchase",
            "eventTime": "1234567890",
            "include_all_properties": False,
            "properties": {
                "revenue": "50",
                "currency": "USD",
            },
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.fetch_responses = {
            "https://api.intercom.io/contacts/search": {
                "status": 200,
                "body": {"total_count": 1, "data": [{"id": "123"}]},
            },
            "https://api.intercom.io/events": {"status": 200, "body": {"ok": True}},
        }

        self.run_function(
            inputs=self.create_inputs(),
            globals={
                "event": {
                    "event": "purchase",
                    "timestamp": "1234567890",
                },
            },
        )

        assert self.get_mock_fetch_calls()[0] == (
            "https://api.intercom.io/contacts/search",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {"query": {"field": "email", "operator": "=", "value": "max@posthog.com"}},
            },
        )

        res = self.get_mock_fetch_calls()[1]
        res[1]["body"]["created_at"] = "1234567890"
        assert self.get_mock_fetch_calls()[1] == (
            "https://api.intercom.io/events",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "event_name": "purchase",
                    "created_at": "1234567890",
                    "email": "max@posthog.com",
                    "metadata": {"revenue": "50", "currency": "USD"},
                },
            },
        )

    def test_body_includes_all_properties_if_set(self):
        self.mock_fetch_response = lambda url, options: {  # type: ignore
            "status": 200,
            "body": {"total_count": 1, "data": [{"id": "123"}]},
        }

        self.run_function(
            inputs=self.create_inputs(include_all_properties=False),
            globals={
                "event": {
                    "event": "purchase",
                    "properties": {"customerType": "B2C"},
                },
            },
        )

        assert self.get_mock_fetch_calls()[1] == (
            "https://api.intercom.io/events",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "event_name": "purchase",
                    "created_at": "1234567890",
                    "email": "max@posthog.com",
                    "metadata": {"revenue": "50", "currency": "USD"},
                },
            },
        )

        self.run_function(
            inputs=self.create_inputs(include_all_properties=True),
            globals={
                "event": {
                    "event": "purchase",
                    "properties": {"customerType": "B2C"},
                },
            },
        )

        assert self.get_mock_fetch_calls()[1] == (
            "https://api.intercom.io/events",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                    "Intercom-Version": "2.11",
                    "Accept": "application/json",
                    "Authorization": "Bearer ACCESS_TOKEN",
                },
                "body": {
                    "event_name": "purchase",
                    "created_at": "1234567890",
                    "email": "max@posthog.com",
                    "metadata": {
                        "revenue": "50",
                        "currency": "USD",
                        "customerType": "B2C",
                    },
                },
            },
        )

    def test_function_requires_identifier(self):
        self.run_function(inputs=self.create_inputs(email=""))

        assert not self.get_mock_fetch_calls()
        assert self.get_mock_print_calls() == [("No email set. Skipping...",)]

    def test_function_errors_on_bad_status(self):
        self.fetch_responses = {
            "https://api.intercom.io/contacts/search": {
                "status": 200,
                "body": {"total_count": 1, "data": [{"id": "123"}]},
            },
            "https://api.intercom.io/events": {
                "status": 400,
                "body": {"error": "error"},
            },
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "Error from intercom api (status 400): {'error': 'error'}"

        self.fetch_responses = {
            "https://api.intercom.io/contacts/search": {
                "status": 400,
                "body": {"error": "error"},
            },
            "https://api.intercom.io/events": {
                "status": 200,
                "body": {"ok": True},
            },
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "Error from intercom api (status 400): {'error': 'error'}"

    def test_function_errors_on_no_unique_contact(self):
        self.mock_fetch_response = lambda *args: {  # type: ignore
            "status": 200,
            "body": {"total_count": 0},
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "No unique contact found. Skipping..."

        self.mock_fetch_response = lambda *args: {  # type: ignore
            "status": 200,
            "body": {"total_count": 2},
        }
        with pytest.raises(UncaughtHogVMException) as e:
            self.run_function(inputs=self.create_inputs())
        assert e.value.message == "No unique contact found. Skipping..."
