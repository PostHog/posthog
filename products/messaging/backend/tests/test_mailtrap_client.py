import io
import uuid
from typing import Any

from django.test import SimpleTestCase, override_settings

import responses
from parameterized import parameterized

from products.messaging.backend.services.mailtrap_client import (
    MailtrapAPIError,
    MailtrapClient,
    MailtrapRateLimited,
    MailtrapResponseTooLarge,
    MailtrapSeveralAccounts,
)

_HOST = "https://mailtrap.io"


def _token() -> str:
    # A new token per test keys a new budget, so tests never share a window.
    return uuid.uuid4().hex


def _account(mailtrap: responses.RequestsMock, *ids: int) -> None:
    mailtrap.add(responses.GET, f"{_HOST}/api/accounts", json=[{"id": account_id} for account_id in ids])


class TestMailtrapClient(SimpleTestCase):
    @parameterized.expand(
        [
            ("rejected", 401, MailtrapAPIError),
            ("denied", 403, MailtrapAPIError),
            ("not_found", 404, MailtrapAPIError),
            ("redirect", 302, MailtrapAPIError),
            ("server_error", 500, MailtrapAPIError),
            ("rate_limited", 429, MailtrapRateLimited),
        ]
    )
    def test_every_error_response_is_closed(self, _name: str, status: int, error: type[Exception]) -> None:
        body = io.BytesIO(b'{"errors": "no"}')
        with responses.RequestsMock() as mailtrap:
            _account(mailtrap, 3814)
            mailtrap.add(
                responses.GET,
                f"{_HOST}/api/domains",
                status=status,
                body=io.BufferedReader(body),
            )

            try:
                MailtrapClient(_token(), max_rate_limit_waits=0, max_transient_retries=0).rows("/api/domains")
            except error:
                # The traceback still holds the response here, so garbage collection can't be what closed it.
                closed = body.closed
            else:
                self.fail("the client returned instead of raising")

        assert closed

    def test_a_token_check_fails_at_once_when_mailtrap_asks_to_slow_down(self) -> None:
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/accounts", status=429)

            with self.assertRaises(MailtrapRateLimited):
                MailtrapClient(_token(), token_check=True).account_id()

            assert len(mailtrap.calls) == 1

    @override_settings(MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET=1)
    def test_a_token_check_draws_on_the_accounts_budget(self) -> None:
        account_id = uuid.uuid4().int % 10**9
        with responses.RequestsMock() as mailtrap:
            _account(mailtrap, account_id)
            mailtrap.add(responses.GET, f"{_HOST}/api/suppressions", json=[])

            MailtrapClient(_token(), token_check=True).get("/api/suppressions")
            with self.assertRaises(MailtrapRateLimited):
                MailtrapClient(_token(), token_check=True).get("/api/suppressions")

            assert [call.request.path_url for call in mailtrap.calls] == [
                "/api/accounts",
                "/api/suppressions",
                "/api/accounts",
            ]

    def test_a_response_past_the_size_cap_fails_before_it_is_parsed(self) -> None:
        # Parsing takes several times a response's size, so the cap stays well under what a worker can hold.
        templates = b'[{"body_html": "' + b"x" * (11 * 1024 * 1024) + b'"}]'
        with responses.RequestsMock() as mailtrap:
            _account(mailtrap, 3814)
            mailtrap.add(responses.GET, f"{_HOST}/api/email_templates", body=templates)

            with self.assertRaises(MailtrapResponseTooLarge):
                MailtrapClient(_token()).rows("/api/email_templates")

    def test_a_token_for_several_accounts_is_refused(self) -> None:
        with responses.RequestsMock() as mailtrap:
            _account(mailtrap, 11, 29)

            with self.assertRaises(MailtrapSeveralAccounts):
                MailtrapClient(_token()).rows("/api/domains")

            assert len(mailtrap.calls) == 1

    @parameterized.expand(
        [
            (
                "suppressions_full_page_without_a_last_id",
                "/api/suppressions",
                [*({"id": f"s{n}", "email": "a@example.com"} for n in range(999)), {"email": "b@example.com"}],
            ),
            (
                "suppressions_row_that_is_not_an_object",
                "/api/suppressions",
                [*({"id": f"s{n}", "email": "a@example.com"} for n in range(999)), "b@example.com"],
            ),
            (
                "contacts_empty_page_with_a_next_token",
                "/api/contacts",
                {"data": [], "pagination": {"next_token": "p2"}},
            ),
        ]
    )
    def test_a_malformed_page_fails_the_scan_rather_than_ending_it(self, _name: str, path: str, page: Any) -> None:
        with responses.RequestsMock() as mailtrap:
            _account(mailtrap, 3814)
            mailtrap.add(responses.GET, f"{_HOST}{path}", json=page)
            client = MailtrapClient(_token())
            pages = client.suppression_pages() if path == "/api/suppressions" else client.contact_pages()

            with self.assertRaises(MailtrapAPIError):
                list(pages)
