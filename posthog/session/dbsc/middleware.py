from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from posthog.session.dbsc import (
    binding as bindings,
    challenges,
    protocol,
)
from posthog.session.dbsc.paths import ENDPOINT_PATHS
from posthog.session.dbsc.rollout import is_available


def _offer_registration(request: HttpRequest, response: HttpResponse) -> None:
    offer_id = bindings.offer_id(request.session)
    if offer_id is None or bindings.is_bound_or_carried(request.session):
        return
    # After the login response, only page loads carry the offer, because Chrome registers once for each offer it sees.
    if not (bindings.is_login_response(request) or request.headers.get("Sec-Fetch-Dest") == "document"):
        return
    challenge = challenges.issue_challenge(challenges.registration_subject(offer_id))
    response[protocol.REGISTRATION_HEADER] = protocol.registration_header_value(challenge)


class DeviceBoundSessionMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not is_available() or request.path in ENDPOINT_PATHS:
            return self.get_response(request)
        response = self.get_response(request)
        # A view can log in another account, which replaces a bound session with one that has an offer.
        _offer_registration(request, response)
        return response
