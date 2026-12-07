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
            ("epoch_milliseconds_in_retry_after", {"Retry-After": "1772798430000"}, 30.0),
            ("epoch_seconds_in_retry_after", {"Retry-After": "1772798430"}, 30.0),
            ("elapsed_epoch_in_retry_after", {"Retry-After": "1772798390000"}, None),
            ("anthropic_utc", {"anthropic-ratelimit-requests-reset": "2026-03-06T12:00:45Z"}, 45.0),
            ("anthropic_offset", {"anthropic-ratelimit-requests-reset": "2026-03-06T12:01:00+00:00"}, 60.0),
            ("anthropic_far_reset_is_capped", {"anthropic-ratelimit-requests-reset": "2026-03-06T13:00:00Z"}, 300.0),
            ("anthropic_elapsed", {"anthropic-ratelimit-requests-reset": "2026-03-06T11:59:55Z"}, None),
            ("anthropic_unreadable", {"anthropic-ratelimit-requests-reset": "in a bit"}, None),
            ("x_rate_limit_reset", {"x-rate-limit-reset": "1772798520"}, 120.0),
            ("x_ratelimit_reset", {"X-RateLimit-Reset": "1772798460"}, 60.0),
            ("delta_in_an_epoch_reset_header", {"X-RateLimit-Reset": "30"}, None),
            ("elapsed_sentry_reset", {"X-Sentry-Rate-Limit-Reset": "1772798395"}, None),
            ("retry_after_wins", {"Retry-After": "5", "X-RateLimit-Reset": "1772798520"}, 5.0),
            ("no_header", {}, None),
        ]
    )
    def test_reads_the_wait_the_response_asks_for(
        self, _name: str, headers: dict[str, str], expected: float | None
    ) -> None:
        assert read_retry_after(_response(headers), now=_NOW, replenish_cap_seconds=300.0) == expected
