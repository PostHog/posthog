from collections.abc import Callable

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.http import HttpRequest, HttpResponseRedirect, JsonResponse
from django.http.response import HttpResponseBase

from posthog.models import User
from posthog.session.account_switching import accounts_cookie_name
from posthog.session.activity import sync_current_session_metadata
from posthog.session.risk import RiskTier, evaluate_session_risk


class UserAuthSessionActivityMiddleware:
    """Refreshes display metadata on the current login session's row (see posthog.session.activity)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        response = self.get_response(request)
        # Same gate as KnownLoginDeviceCookieMiddleware: only session-authenticated requests. The
        # helper itself skips impersonation.
        if (
            isinstance(request.user, User)
            and BACKEND_SESSION_KEY in request.session
            and not getattr(response, "streaming", False)
        ):
            sync_current_session_metadata(request)
        return response


class SessionRiskMiddleware:
    """Evaluates session risk in the request phase. On an effective HIGH tier, flushes the session
    server-side and redirects to login; otherwise continues. All flag gating and report-only
    telemetry live in `evaluate_session_risk` — this only enforces the end action."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        # Kill-switch (on by default, off in the test suite). Gated here rather than in
        # evaluate_session_risk so the per-request feature-flag check doesn't run — and thus can't
        # pollute tests that assert posthoganalytics.feature_enabled call counts — when disabled.
        if not settings.SESSION_RISK_ENABLED:
            return self.get_response(request)
        if isinstance(request.user, User) and BACKEND_SESSION_KEY in request.session:
            if evaluate_session_risk(request) == RiskTier.HIGH:
                request.session.flush()  # kills the shared cookie server-side
                # HttpResponseRedirect (not shortcuts.redirect) — the target is a literal path, so
                # skip reverse-resolution, which would import the whole URLconf on the hot path.
                return HttpResponseRedirect("/login?reason=session_risk")
        return self.get_response(request)


EXPECTED_USER_HEADER = "X-PostHog-Expected-User"
# A form post cannot set a header, so the logout form sends the same value as a field.
EXPECTED_USER_FORM_FIELD = "expected_user"


class ExpectedUserMiddleware:
    """Refuses a request from a page that was loaded for another account than the session's.

    A switch in one tab changes the session for every tab. The web app sends the uuid of the user its
    page was loaded for, and on a 409 it reloads, so a stale tab never reads or writes as the new account.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        logout_form_user_uuid = _expected_user_from_logout_form(request)
        expected_user_uuid = request.headers.get(EXPECTED_USER_HEADER) or logout_form_user_uuid
        if expected_user_uuid and _session_belongs_to_another_account(request, expected_user_uuid):
            if logout_form_user_uuid:
                # The logout form navigates the tab, so it gets a page of the account the browser uses now.
                return HttpResponseRedirect("/")
            return JsonResponse(
                {
                    "type": "authentication_error",
                    "code": "account_switched",
                    "detail": "This browser switched to another account. Reload the page.",
                    "attr": None,
                },
                status=409,
            )
        return self.get_response(request)


def _expected_user_from_logout_form(request: HttpRequest) -> str | None:
    if request.method != "POST" or request.path.rstrip("/") != "/logout":
        return None
    return request.POST.get(EXPECTED_USER_FORM_FIELD) or None


def _session_belongs_to_another_account(request: HttpRequest, expected_user_uuid: str) -> bool:
    user = request.user
    if isinstance(user, User) and user.is_authenticated:
        return str(user.uuid) != expected_user_uuid

    # With parked accounts, a signed-out request means another tab set this account aside to add one.
    # It gets the reload, because the 401 path posts a logout that ends that tab's unfinished login.
    return bool(request.COOKIES.get(accounts_cookie_name()))
