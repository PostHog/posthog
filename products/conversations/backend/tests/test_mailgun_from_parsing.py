from django.test import SimpleTestCase

from parameterized import parameterized

from products.conversations.backend.services.mailgun_events import _parse_from_header


class TestInboundFromHeaderParsing(SimpleTestCase):
    @parameterized.expand(
        [
            ("plain_display_name", "Alex Smith <alex@example.com>", ("Alex Smith", "alex@example.com")),
            ("bare_address", "alex@example.com", ("", "alex@example.com")),
            # Mailgun decodes RFC 2047 headers and strips the quotes, so a comma in a display name
            # reaches parseaddr unquoted and makes it split the mailbox in two.
            (
                "unquoted_comma_display_name",
                "Doe, Jérôme <jerome@customer.com>",
                ("Doe, Jérôme", "jerome@customer.com"),
            ),
            # A real multi-mailbox header must not be silently collapsed to the last address.
            (
                "multiple_mailboxes_fall_back_to_envelope",
                "Doe, Jérôme <jerome@customer.com>, Other <other@example.com>",
                ("", ""),
            ),
        ]
    )
    def test_parse_from_header(self, _name: str, header: str, expected: tuple[str, str]) -> None:
        self.assertEqual(_parse_from_header(header), expected)
