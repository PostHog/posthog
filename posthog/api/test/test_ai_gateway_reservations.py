import json
from datetime import datetime
from typing import Any, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings

import jwt
import requests
from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from ee.models.license import License, LicenseManager

BILLING_POST = "ee.billing.billing_manager.http_session.post"
RESERVATION_ID = "0194b1d0-2a7e-7f31-8c55-6e0f9b3d2a47"
RESERVATIONS_URL = "/api/internal/ai_gateway/reservations"
SPENT = [{"product": "posthog_ai", "day": "2026-12-02", "credit_paid_micros": 12_000_000}]

ROUTES = [
    ("reserve", RESERVATIONS_URL, "ai_reserve_requested", "reservations", {"wanted_micros": 50_000_000}),
    (
        "consume",
        f"{RESERVATIONS_URL}/{RESERVATION_ID}/consume",
        "ai_consume_requested",
        f"reservations/{RESERVATION_ID}/consume",
        {"reservation_id": RESERVATION_ID, "spent": SPENT},
    ),
    (
        "settle",
        f"{RESERVATIONS_URL}/{RESERVATION_ID}/settle",
        "ai_settle_requested",
        f"reservations/{RESERVATION_ID}/settle",
        {"reservation_id": RESERVATION_ID, "spent": SPENT},
    ),
    (
        "continue",
        f"{RESERVATIONS_URL}/{RESERVATION_ID}/continue",
        "ai_continue_requested",
        f"reservations/{RESERVATION_ID}/continue",
        {"reservation_id": RESERVATION_ID, "spent": SPENT, "wanted_micros": 50_000_000},
    ),
]


@override_settings(AI_GATEWAY_INTERNAL_TOKEN="gateway-token")
@patch("ee.billing.billing_manager.BILLING_SERVICE_URL", "http://billing.test")
class TestAIGatewayReservations(BaseTest):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        license = super(LicenseManager, cast(LicenseManager, License.objects)).create(
            key="key123::key123", plan="enterprise", valid_until=datetime(2038, 1, 19, 3, 14, 7)
        )
        patcher = patch("posthog.api.ai_gateway_reservations.get_cached_instance_license", return_value=license)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _envelope(self, message_type: str, **body: object) -> dict:
        signed = {
            "type": message_type,
            "version": 1,
            "audience": "billing",
            "organization_id": str(self.organization.id),
            "operation_id": "6f1c2a90-op",
            **body,
        }
        return {
            # The trailing newline that Go's json.Encoder writes is part of what the gateway signed.
            "body": json.dumps(signed) + "\n",
            "signed_at": "2026-12-02T18:04:05Z",
            "key_id": "ai-gateway-us-1",
            "signature": "9a41e0",
        }

    def _settle(self, **body: object) -> dict:
        return self._envelope("ai_settle_requested", reservation_id=RESERVATION_ID, spent=SPENT, **body)

    def _call(self, url: str, envelope: dict, authorization: str | None = "Bearer gateway-token"):
        headers: dict[str, Any] = {"HTTP_AUTHORIZATION": authorization} if authorization is not None else {}
        return self.client.post(url, envelope, format="json", **headers)

    @parameterized.expand(ROUTES)
    def test_passes_the_call_to_billing_and_its_answer_back_byte_for_byte(
        self, _name, url, message_type, billing_path, fields
    ):
        envelope = self._envelope(message_type, **fields)
        answered = json.dumps({"type": message_type.replace("_requested", "_answered")})
        # Spaced unlike json.dumps, so a relay that parses billing's answer and serializes it again changes it.
        answer = (
            f'{{"body":  {json.dumps(answered)},  "signed_at":  "2026-12-02T18:04:06Z",  '
            f'"key_id":  "billing-us-1",  "signature":  "7c2d41"}}'
        ).encode()
        with patch(BILLING_POST, return_value=MagicMock(status_code=200, content=answer)) as billing:
            response = self._call(url, envelope)

        assert response.status_code == status.HTTP_200_OK
        assert response.content == answer
        assert response["Content-Type"] == "application/json"
        assert billing.call_args.args[0] == f"http://billing.test/api/ai-credits/{billing_path}"
        assert billing.call_args.kwargs["json"] == envelope
        token = billing.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        assert (claims["service_action"], claims["organization_id"]) == ("ai_credit_reload", str(self.organization.id))

    @parameterized.expand(ROUTES)
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch("posthog.rate_limit.BurstRateThrottle.rate", new="1/minute")
    def test_the_api_rate_limits_never_hold_back_the_gateway(
        self, _name, url, message_type, billing_path, fields, _rate_limits
    ):
        cache.clear()
        self.addCleanup(cache.clear)
        answer = b'{"body":"{}","signed_at":"2026-12-02T18:04:06Z","key_id":"billing-us-1","signature":"7c2d41"}'
        with patch(BILLING_POST, return_value=MagicMock(status_code=200, content=answer)):
            responses = [
                self._call(url, self._envelope(message_type, **{**fields, "operation_id": f"op-{index}"}))
                for index in range(3)
            ]

        assert [response.status_code for response in responses] == [status.HTTP_200_OK] * 3

    @parameterized.expand(
        [
            ("billing_could_not_read_the_call", 400, status.HTTP_400_BAD_REQUEST),
            ("billing_rejected_the_signature", 401, status.HTTP_401_UNAUTHORIZED),
            ("organization_does_not_buy", 403, status.HTTP_403_FORBIDDEN),
            ("billing_does_not_know_the_reservation", 404, status.HTTP_404_NOT_FOUND),
            ("billing_refused_the_call", 409, status.HTTP_409_CONFLICT),
            ("billing_rate_limited", 429, status.HTTP_503_SERVICE_UNAVAILABLE),
            ("billing_failed", 500, status.HTTP_503_SERVICE_UNAVAILABLE),
            ("billing_unavailable", 503, status.HTTP_503_SERVICE_UNAVAILABLE),
            ("billing_answered_without_an_envelope", 204, status.HTTP_503_SERVICE_UNAVAILABLE),
        ]
    )
    def test_answers_for_billing_in_its_own_words_and_logs_billings_answer(
        self, _name, billing_status, expected_status
    ):
        billing_answer = MagicMock(status_code=billing_status, text='{"detail": "billing\'s own words"}')
        with patch(BILLING_POST, return_value=billing_answer), capture_logs() as logs:
            response = self._call(f"{RESERVATIONS_URL}/{RESERVATION_ID}/settle", self._settle())

        assert response.status_code == expected_status
        assert "billing's own words" not in response.content.decode()
        refusals = [log for log in logs if log["event"] == "ai_gateway_reservation_billing_refused"]
        assert [(log["status"], log["body"]) for log in refusals] == [
            (billing_status, '{"detail": "billing\'s own words"}')
        ]

    @parameterized.expand(
        [
            ("billing_timed_out", requests.Timeout("read timed out")),
            ("anything_else_failed", ValueError("billing's own words")),
        ]
    )
    def test_no_answer_from_billing_asks_for_the_same_operation_again(self, _name, error):
        with patch(BILLING_POST, side_effect=error):
            response = self._call(f"{RESERVATIONS_URL}/{RESERVATION_ID}/settle", self._settle())

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "same operation ID" in response.json()["detail"]
        assert "billing's own words" not in response.content.decode()

    @parameterized.expand(
        [
            ("signature_not_a_string", RESERVATIONS_URL, "ai_reserve_requested", {}, {"signature": 5}, 400),
            ("body_not_json", RESERVATIONS_URL, "ai_reserve_requested", {}, {"body": "not json"}, 400),
            (
                "type_of_another_route",
                f"{RESERVATIONS_URL}/{RESERVATION_ID}/consume",
                "ai_settle_requested",
                {},
                {},
                400,
            ),
            (
                "body_names_another_reservation",
                f"{RESERVATIONS_URL}/{RESERVATION_ID}/consume",
                "ai_consume_requested",
                {"reservation_id": "0194b1d0-2a7e-7f31-8c55-000000000000"},
                {},
                400,
            ),
            (
                "body_names_no_reservation",
                f"{RESERVATIONS_URL}/{RESERVATION_ID}/settle",
                "ai_settle_requested",
                {"reservation_id": None},
                {},
                400,
            ),
            (
                "path_not_a_reservation_id",
                f"{RESERVATIONS_URL}/not-a-reservation/continue",
                "ai_continue_requested",
                {"reservation_id": RESERVATION_ID},
                {},
                400,
            ),
            (
                "unknown_organization",
                RESERVATIONS_URL,
                "ai_reserve_requested",
                {"organization_id": "01234567-89ab-4def-8123-456789abcdef"},
                {},
                404,
            ),
        ]
    )
    def test_a_call_it_cannot_pass_on_never_reaches_billing(
        self, _name, url, message_type, body, fields, expected_status
    ):
        with patch(BILLING_POST) as billing:
            response = self._call(url, {**self._envelope(message_type, **body), **fields})

        assert response.status_code == expected_status
        billing.assert_not_called()

    @parameterized.expand([("another_token", "Bearer another-token"), ("no_credentials", None)])
    def test_rejected_credentials_never_reach_billing(self, _name, authorization):
        with patch(BILLING_POST) as billing:
            response = self._call(
                RESERVATIONS_URL, self._envelope("ai_reserve_requested", wanted_micros=1), authorization
            )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        billing.assert_not_called()
