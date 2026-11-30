import re
import json
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urlparse

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import ensure_csrf_cookie

from posthog.api.oauth.device import pending_device_connection
from posthog.api.oauth.views import login_required_with_pending_connection
from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.helpers.sso import IDP_SIGNUP_CONTINUATION_SESSION_KEY, IDP_SSO_BACKENDS
from posthog.models.instance_setting import get_instance_setting
from posthog.models.user import User
from posthog.templatetags.posthog_filters import TolerantJSONEncoder
from posthog.utils import add_user_app_context, feature_flag_bootstrap, full_stage_user_app_context, render_template
from posthog.views import login_required

from products.workflows.backend.facade.advent_calendar import advent_link_preview
from products.workflows.backend.facade.contracts import AdventLinkPreview

APP_POSTHOG_HOST = "app.posthog.com"
# Canonical per-region hosts a `ph_current_instance` cookie is allowed to resolve to.
# Restricting to this set keeps the cookie from being turned into an open redirect.
_REGION_HOSTS = {"us.posthog.com", "eu.posthog.com"}


@frozen
class _PageMetadata:
    title: str
    description: str
    self_hosted_description: str


# Same share image as posthog.com, so links to the app and the website preview alike.
_PREVIEW_IMAGE_URL = "https://posthog.com/images/og/default.png"

# Each title matches the document title the SPA sets for the scene, so the tab title doesn't change when the app boots.
_PUBLIC_PAGE_METADATA: dict[str, _PageMetadata] = {
    "/login": _PageMetadata(
        title="Log in • PostHog",
        description="Log in to PostHog, the single platform for engineers to analyze, test, observe, and deploy new features.",
        self_hosted_description="Log in to your self-hosted PostHog instance.",
    ),
    "/signup": _PageMetadata(
        title="Sign up • PostHog",
        description=(
            "Create a free PostHog account to analyze, test, observe, and deploy new features. "
            "Every product has a monthly free tier, and no credit card is required."
        ),
        self_hosted_description="Create an account on your self-hosted PostHog instance.",
    ),
}


@frozen
class _LoginLinkPreview:
    next_pattern: re.Pattern[str]
    build: Callable[[], AdventLinkPreview]


_LOGIN_LINK_PREVIEWS: tuple[_LoginLinkPreview, ...] = (
    _LoginLinkPreview(
        next_pattern=re.compile(r"(?:/project/[0-9]+)?/workflows/advent/?"),
        build=advent_link_preview,
    ),
)


def _login_link_preview_context(request: HttpRequest) -> dict[str, str]:
    next_path = request.GET.get("next")
    if next_path is None:
        return {}
    for login_link_preview in _LOGIN_LINK_PREVIEWS:
        if login_link_preview.next_pattern.fullmatch(next_path):
            link_preview = login_link_preview.build()
            return {
                "og_title": link_preview.title,
                "og_description": link_preview.description,
                "og_url": link_preview.url,
                "preview_image_url": link_preview.image_url,
                "preview_image_alt": link_preview.image_alt,
                "preview_image_width": str(link_preview.image_width),
                "preview_image_height": str(link_preview.image_height),
            }
    return {}


def _structured_data_json(metadata: _PageMetadata, canonical_url: str) -> str:
    structured_data = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": metadata.title,
        "description": metadata.description,
        "url": canonical_url,
        "isPartOf": {"@type": "WebSite", "name": "PostHog", "url": settings.SITE_URL},
        "about": {
            "@type": "SoftwareApplication",
            "name": "PostHog",
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
            "url": "https://posthog.com",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        },
        # Matches the Organization that posthog.com publishes, so search engines tie the app to the same entity.
        "publisher": {
            "@type": "Organization",
            "name": "PostHog",
            "url": "https://posthog.com",
            "logo": "https://posthog.com/brand/posthog-logo-stacked.png",
            "sameAs": [
                "https://twitter.com/PostHog",
                "https://github.com/PostHog",
                "https://www.linkedin.com/company/posthog",
            ],
        },
    }
    # The template renders this inside <script> with |safe, so no character may close the element.
    return json.dumps(structured_data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def is_indexable_page(path: str) -> bool:
    """Whether search engines may index the page at `path`. Only the public pages with search
    metadata qualify, so an invite link such as `/signup/<id>` does not."""
    return path.rstrip("/") in _PUBLIC_PAGE_METADATA


def public_page_metadata_context(request: HttpRequest) -> dict[str, str]:
    """Template context for the search and link-preview tags of a public page, or an empty
    dict for every other path. The canonical URL drops the query string, so links such as
    `/login?next=...` count as one page."""
    path = request.path.rstrip("/")
    metadata = _PUBLIC_PAGE_METADATA.get(path)
    if metadata is None:
        return {}
    canonical_url = f"{settings.SITE_URL}{path}"
    if not is_cloud():
        return {
            "page_title": metadata.title,
            "page_description": metadata.self_hosted_description,
            "canonical_url": canonical_url,
            "og_title": metadata.title,
            "og_description": metadata.self_hosted_description,
            "og_url": canonical_url,
        }
    return {
        "page_title": metadata.title,
        "page_description": metadata.description,
        "canonical_url": canonical_url,
        "og_title": metadata.title,
        "og_description": metadata.description,
        "og_url": canonical_url,
        "preview_image_url": _PREVIEW_IMAGE_URL,
        "twitter_site": "@PostHog",
        "structured_data_json": _structured_data_json(metadata, canonical_url),
        **(_login_link_preview_context(request) if path == "/login" else {}),
    }


def region_host_from_current_instance(cookie_value: str | None) -> str | None:
    """Map a `ph_current_instance` cookie (an instance SITE_URL) to its canonical region
    host, or None when it isn't a recognized cloud region. Mirrors the frontend
    `cleanedCookieSubdomain` in RedirectToLoggedInInstance.tsx — the value is sometimes
    wrapped in quotes by the cookie serializer, so strip those before parsing."""
    if not cookie_value:
        return None
    hostname = urlparse(cookie_value.replace('"', "")).hostname
    return hostname if hostname in _REGION_HOSTS else None


def app_region_redirect(request: HttpRequest) -> HttpResponseRedirect | None:
    """For `app.posthog.com` page loads, send the browser to the region the user is
    actually logged into (per the `ph_current_instance` cookie), preserving the path and
    query. Falls back to the `REDIRECT_APP_TO_US` instance setting when there's no region
    cookie. Returns None when no redirect applies so callers render normally.

    This has to run before the `login_required` auth gate: `app.posthog.com` is the US
    backend, so an EU user hitting a deep link like /organization/billing is otherwise
    bounced to /login on US first, and only the login page honors the cookie."""
    if request.method not in ("GET", "HEAD"):
        return None
    if request.get_host().split(":")[0] != APP_POSTHOG_HOST:
        return None

    target_host = region_host_from_current_instance(request.COOKIES.get("ph_current_instance"))
    if target_host is None and get_instance_setting("REDIRECT_APP_TO_US"):
        target_host = "us.posthog.com"
    if target_host is None:
        return None

    url = "https://{}{}".format(target_host, request.get_full_path())
    if url_has_allowed_host_and_scheme(url, target_host, True):
        return HttpResponseRedirect(url)
    return None


@ensure_csrf_cookie
def _render_home(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    return render_template("index.html", request, public_page_metadata_context(request))


# Wrapped once at import time (as `login_required(home)` used to be) so the catch-all
# authenticated route doesn't rebuild the wrapper on every request.
_login_required_render_home = login_required(_render_home)


def _social_signup_continuation(request: HttpRequest) -> HttpResponseRedirect | None:
    """Older frontend bundles navigate home instead of following the social signup continuation URL."""
    session = getattr(request, "session", {})
    token = session.pop(IDP_SIGNUP_CONTINUATION_SESSION_KEY, None)
    backend = session.get("backend")
    if (
        not token
        or token != session.get("partial_pipeline_token")
        or backend not in IDP_SSO_BACKENDS
        or request.user.is_authenticated
        or request.GET.get("error_code")
    ):
        return None
    from posthog.helpers.two_factor_session import CODE_BASED_VERIFICATION_SSO_SESSION_KEY

    if session.get(CODE_BASED_VERIFICATION_SSO_SESSION_KEY):
        return None
    return HttpResponseRedirect(reverse("social:complete", args=[backend]))


def home(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    """Entrypoint for the unauthenticated frontend routes (login, signup, …). Runs the
    cross-region redirect before rendering so `app.posthog.com` visitors land on their
    logged-in region (see `app_region_redirect`)."""
    region_redirect = app_region_redirect(request)
    if region_redirect is not None:
        return region_redirect
    continuation = _social_signup_continuation(request)
    if continuation is not None:
        return continuation
    return _render_home(request, *args, **kwargs)


def home_with_region_redirect(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    """Catch-all entrypoint for authenticated frontend routes. The cross-region redirect
    runs before `login_required` so `app.posthog.com` deep links reach the right region
    without a detour through the login page (see `app_region_redirect`). It wraps
    `_render_home` rather than `home` so the redirect check runs exactly once per request."""
    region_redirect = app_region_redirect(request)
    if region_redirect is not None:
        return region_redirect
    continuation = _social_signup_continuation(request)
    if continuation is not None:
        return continuation
    return _login_required_render_home(request, *args, **kwargs)


_device_login_required_render_home = login_required_with_pending_connection(pending_device_connection)(_render_home)


def device_approval_page(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    """Entrypoint for `/device`, where a person approves a device login.

    A signed-out visitor without a code gets the page, so they can type the code before they
    log in. With a code, the login redirect carries the pending-connection cookie, so the
    login, signup and verification screens can name the app and signup can skip onboarding.
    """
    region_redirect = app_region_redirect(request)
    if region_redirect is not None:
        return region_redirect
    if not request.user.is_authenticated and not request.GET.get("code"):
        return _render_home(request, *args, **kwargs)
    return _device_login_required_render_home(request, *args, **kwargs)


def app_context(request: HttpRequest) -> JsonResponse:
    """The signed-in user's part of the app context, for an app page rendered without it.

    The `boot` stage, the default, has what the first screen reads. The page boots on it, then fetches the `full`
    stage for the rest."""
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Authentication credentials were not provided."}, status=401)
    stage = request.GET.get("stage", "boot")
    if stage == "full":
        body: dict[str, Any] = {"app_context": full_stage_user_app_context(request)}
    elif stage == "boot":
        posthog_app_context: dict[str, Any] = {}
        add_user_app_context(request, posthog_app_context, stage="boot")
        body = {
            "app_context": posthog_app_context,
            "feature_flags": feature_flag_bootstrap(cast(User, request.user), posthog_app_context["current_user"]),
        }
    else:
        return JsonResponse({"detail": "stage must be boot or full."}, status=400)
    response = JsonResponse(body, encoder=TolerantJSONEncoder)
    patch_cache_control(response, no_store=True)
    return response
