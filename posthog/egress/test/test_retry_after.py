from django.test import SimpleTestCase

import requests
from parameterized import parameterized

from posthog.egress.transport.retry_after import read_retry_after

# 2026-03-06T12:00:00Z
_NOW = 1_772_798_400.0


def _response(headers: dict[str, str]) -> requests.Response:
    response = requests.Response()
    response.status_code = 429
    response.headers.update(headers)
    return response


class TestReadRetryAfter(SimpleTestCase):
    @parameterized.expand(
        [
            ("delta_seconds", {"Retry-After": "45"}, 45.0),
            ("fractional_delta_seconds", {"Retry-After": " 1.5 "}, 1.5),
            ("negative_delta_seconds", {"Retry-After": "-3"}, 0.0),
            ("http_date", {"Retry-After": "Fri, 06 Mar 2026 12:00:30 GMT"}, 30.0),
            ("http_date_in_the_past", {"Retry-After": "Fri, 06 Mar 2026 11:59:00 GMT"}, 0.0),
            ("unreadable_retry_after", {"Retry-After": "in a bit"}, None),
            ("infinite_retry_after", {"Retry-After": "inf"}, None),
            ("empty_retry_after", {"Retry-After": "  "}, None),
            ("vendor_reset_header_is_left_to_the_domain", {"X-RateLimit-Reset": "1772798460"}, None),
            ("no_header", {}, None),
        ]
    )
    def test_reads_the_wait_the_response_asks_for(
        self, _name: str, headers: dict[str, str], expected: float | None
    ) -> None:
        assert read_retry_after(_response(headers), _NOW) == expected
