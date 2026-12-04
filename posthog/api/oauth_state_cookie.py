from django.http import HttpRequest, HttpResponse

from posthog.models.integration import OAUTH_STATE_MAX_AGE_SECONDS

# pinned: cookie name prefix — integrationsLogic.ts builds the same name to verify the callback.
OAUTH_STATE_COOKIE_PREFIX = "ph_oauth_state_"
OAUTH_STATE_COOKIE_KEY_LENGTH = 16


def oauth_state_cookie_name(token: str) -> str:
    return f"{OAUTH_STATE_COOKIE_PREFIX}{token[:OAUTH_STATE_COOKIE_KEY_LENGTH]}"


def set_oauth_state_cookie(request: HttpRequest, response: HttpResponse, token: str) -> None:
    # One cookie per flow, so a parallel connect cannot overwrite it. Not HttpOnly: integrationsLogic.ts reads it.
    # nosemgrep: python.django.security.audit.secure-cookies.django-secure-set-cookie (OAuth state, short-lived, read by the callback page)
    response.set_cookie(
        oauth_state_cookie_name(token),
        token,
        max_age=OAUTH_STATE_MAX_AGE_SECONDS,
        samesite="Lax",
        secure=request.is_secure(),
    )


def delete_oauth_state_cookies(request: HttpRequest, response: HttpResponse) -> None:
    # A connect pending at logout must not finish under the next account on this browser.
    for name in request.COOKIES:
        if name.startswith(OAUTH_STATE_COOKIE_PREFIX):
            response.delete_cookie(name, samesite="Lax")
