"""The Content Security Policy PostHog serves, and the middleware that attaches it.

The policy lives apart from the other middleware so that the `master` branch ruleset can
require a team-security review for every change to this file.
"""

import re
import json
import math
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit
from uuid import UUID

from django.conf import settings
from django.http import HttpRequest, HttpResponse

from posthog.cloud_utils import get_api_host, is_cloud, is_hobby
from posthog.constants import POSTHOG_JS_CLOUD_HOST, POSTHOG_JS_CLOUD_TOKEN
from posthog.dataclasses import frozen
from posthog.models.utils import generate_random_token
from posthog.ph_client import PH_US_API_KEY, PH_US_HOST

_POSTHOG_CSP_REPORT_ENDPOINT = f"{PH_US_HOST}/report/?token={PH_US_API_KEY}&v=2"

# posthog-js replaces a session after 30 minutes idle (its default, which the app keeps) or after 24 hours.
# The header is built before posthog-js runs, so a session past either limit is about to be replaced.
POSTHOG_JS_SESSION_IDLE_TIMEOUT_MS = 30 * 60 * 1000
POSTHOG_JS_SESSION_LENGTH_LIMIT_MS = 24 * 60 * 60 * 1000


def csp_report_endpoint(**params: str) -> str:
    """The URL browsers report CSP violations and crashes to, or "" when reporting is turned off."""
    endpoint = settings.CSP_REPORT_ENDPOINT
    if endpoint is None:
        # Only deployments PostHog runs report to PostHog. Violations from an instance we do not
        # run tell us nothing we can act on, and reporting sends that instance's document URLs to a
        # destination its operator never chose. The gate is cloud rather than hobby because a
        # self-hosted install with DEBUG set runs in the local mode, not the hobby one.
        endpoint = _POSTHOG_CSP_REPORT_ENDPOINT if is_cloud() else ""
    if not endpoint or not params:
        return endpoint
    # The endpoint carries the destination's project token and report version, so a param the caller
    # passes replaces the one already there rather than repeating it.
    parts = urlsplit(endpoint)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return parts._replace(query=urlencode(query)).geturl()


@frozen
class PosthogJsSession:
    id: str
    last_activity_ms: float
    started_ms: float

    def is_live(self, now_ms: float) -> bool:
        idle_ms = now_ms - self.last_activity_ms
        age_ms = now_ms - self.started_ms
        return idle_ms <= POSTHOG_JS_SESSION_IDLE_TIMEOUT_MS and age_ms <= POSTHOG_JS_SESSION_LENGTH_LIMIT_MS


def parse_posthog_js_session(cookie: str) -> PosthogJsSession | None:
    """Reads `$sesid` from a posthog-js cookie, which is URL-encoded JSON.

    `$sesid` holds [last activity in ms, session id, session start in ms].
    """
    try:
        last_activity_ms, session_id, started_ms = json.loads(unquote(cookie))["$sesid"]

        # The browser controls the cookie and the id lands in a response header, so only a UUID passes.
        session = PosthogJsSession(
            id=str(UUID(session_id)),
            last_activity_ms=float(last_activity_ms),
            started_ms=float(started_ms),
        )
    # A cookie-sized integer can overflow a float, and deeply nested JSON exhausts the recursion limit.
    # Both must give None here, because an exception would turn every HTML response into a 500.
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return None

    # json.loads accepts Infinity and NaN, and an infinite last activity would keep a session live forever.
    if not (math.isfinite(session.last_activity_ms) and math.isfinite(session.started_ms)):
        return None

    return session


def posthog_js_session_id(request: HttpRequest, report_endpoint: str) -> str | None:
    """The live posthog-js session in this browser for the project that `report_endpoint` reports to.

    This is best effort, because the header is fixed when the document loads and the server sees only
    the cookie. A session that posthog-js rotates later in the same document keeps the old id. When
    another subdomain wrote a different session to the shared cookie, the app keeps its localStorage
    session, so that document's reports join the other subdomain's recording.
    """
    # posthog-js names its cookie after the project token, so only that project's session is read.
    token = dict(parse_qsl(urlsplit(report_endpoint).query)).get("token")
    cookie = request.COOKIES.get(f"ph_{token}_posthog") if token else None
    if not cookie:
        return None

    session = parse_posthog_js_session(cookie)
    if session is None or not session.is_live(now_ms=time.time() * 1000):
        return None

    return session.id


def object_storage_upload_source() -> str:
    """The `connect-src` source a browser POSTs a presigned upload to, or "" when there is none.

    A file the user attaches goes straight from the page to object storage: the API hands out a
    presigned POST and the bytes never pass through Django, so the store's public endpoint has to
    be a `connect-src` the policy names. The bucket is part of the source because in cloud that
    endpoint is shared S3, and an origin on its own would let injected script POST to every other
    bucket on the same host.

    Returns "" for a deployment that serves object storage from its own origin, which `'self'`
    already covers, and for one that has not configured the store at all.

    The source is https whatever the endpoint says, because a bucket reached over plaintext is
    not something to admit. The dev store runs on http, so it keeps its scheme the way the other
    localhost sources in this policy do.
    """
    parts = urlsplit(settings.OBJECT_STORAGE_PUBLIC_ENDPOINT)
    bucket = settings.OBJECT_STORAGE_BUCKET
    if parts.scheme not in ("http", "https") or not parts.netloc or not bucket:
        return ""
    scheme = parts.scheme if settings.DEBUG or settings.TEST else "https"
    return f"{scheme}://{parts.netloc}/{bucket}"


# Admin pages that mount a React app. Each one widens the admin policy, so adding a page here goes through review
# of this file. A page also has to mark its response with `admit_admin_bundle`.
ADMIN_BUNDLE_PATHS = frozenset({"/admin/console/tools/agent-release-pipeline/"})


def admit_admin_bundle(response: HttpResponse) -> HttpResponse:
    """Let this staff page load the frontend bundle from `JS_URL`, for an admin page in `ADMIN_BUNDLE_PATHS`.

    The JSON responses on the same URL stay unmarked, so only the HTML shell gets the wider policy.
    """
    response.admits_admin_bundle = True  # type: ignore[attr-defined]
    return response


# The full path, matched exactly. Django sends every unmatched path to the app catch-all, so a
# prefix match would also hand the app document this policy and stop it from starting.
REPLAY_PLAYER_FRAME_PATH = "/replay_player_frame/index.html"

# The app policy names only PostHog origins in `frame-ancestors`. Enforcing that directive on these
# paths stops every embedded dashboard, shared link and survey from rendering on a customer's site,
# so these documents get the app policy without it.
#
# The list follows `posthog/urls.py`. The Contour ingress keeps a similar list in
# `charts/argocd/contour-ingress/values/values.{dev,prod-us,prod-eu}.yaml`, which omits
# the bare `/exporter`. Sync to the URL patterns, not to that list.
EMBEDDABLE_PATH_PREFIXES = (
    "/shared_dashboard/",
    "/shared/",
    "/embedded/",
    "/exporter/",
    "/external_surveys/",
)
EMBEDDABLE_PATHS = frozenset({"/render_query", "/exporter"})


# The cloud hosts a local app signs in against. Keep in sync with `OAUTH_REGIONS` in
# `frontend/src/lib/utils/oauthClient.ts`, which exchanges the code at the region's `/oauth/token/`
# and then sends every API call to that host.
CLOUD_OAUTH_REGION_HOSTS = ("https://us.posthog.com", "https://eu.posthog.com")


def is_embeddable_document(path: str) -> bool:
    return path in EMBEDDABLE_PATHS or path.startswith(EMBEDDABLE_PATH_PREFIXES)


# The embeddable documents that only report the app policy, on every install.
#
# The pattern matches the routes in `posthog/urls.py` exactly. The path picks the policy for a whole
# document, and the app can navigate inside it, so an unrouted subpath gets the enforced policy.
#
# The image exporter in `products/exports/backend/tasks/image_exporter.py` loads the bare `/exporter`
# render document in a headless browser. A replay export can evaluate a string as script in an
# about:blank frame of that render, and the frame inherits this policy, which has no 'unsafe-eval'.
# An enforced policy would refuse that `eval`, and the effect on the exported image is unknown, so
# the document stays report-only until the caller of that `eval` is traced. `/exporter/<token>`
# serves the shared page, so it enforces like `/shared/`.
#
# The hosted survey view sets its own policy, so the app policy reaches `/external_surveys/` only on
# a response that the view did not build. No report shows how such a response behaves under an
# enforced policy.
# The auth page serves password login on both paths without a reload, and an invite link opens /signup/<invite id>
AUTH_DOCUMENT_PATHS = re.compile(r"/(?:login|signup)/?|/signup/[0-9a-fA-F-]{36}/?")

# The auth page asks the other region's login precheck about an email that has no account in this region.
OTHER_REGION_LOGIN_PRECHECK_SOURCES = {
    "US": "https://eu.posthog.com/api/login/precheck/",
    "EU": "https://us.posthog.com/api/login/precheck/",
}


def other_region_precheck_connect_source(path: str) -> str:
    source = OTHER_REGION_LOGIN_PRECHECK_SOURCES.get(settings.CLOUD_DEPLOYMENT or "")
    return f" {source}" if source and AUTH_DOCUMENT_PATHS.fullmatch(path) else ""


REPORT_ONLY_ROUTES = re.compile(r"/exporter|/external_surveys/[^/]+/?")


def is_report_only_document(path: str) -> bool:
    return REPORT_ONLY_ROUTES.fullmatch(path) is not None


def app_frame_ancestor_sources() -> list[str]:
    """The origins that may frame the app, as `frame-ancestors` sources.

    A frame the app embeds has these origins in its ancestor chain too, so its own policy must
    admit them.
    """
    sources = ["https://posthog.com", "https://preview.posthog.com"]
    if not (settings.DEBUG or settings.TEST) and settings.SITE_URL.endswith(".dev.posthog.dev"):
        # The posthog.com dev server frames the dev app.
        sources.append("http://localhost:8001")
    return sources


def app_csp_header_name(path: str) -> str:
    if is_report_only_document(path):
        return "Content-Security-Policy-Report-Only"
    if is_hobby():
        # A self-hosted install reports its violations nowhere, and its asset hosts can differ from
        # ours, so an enforced policy there would break pages with no signal.
        return "Content-Security-Policy-Report-Only"
    return "Content-Security-Policy"


_WILDCARD_SOURCES = frozenset({"https://*.posthog.com", "https://*.i.posthog.com"})
# The wildcard app policy and the admin policy report as v=2, through the default endpoint above. Reports
# tagged v=3 came from a report-only shadow of the narrowed policy, so reusing 3 would mix the two in one query.
NARROWED_APP_POLICY_REPORT_VERSION = "4"
# Reports tagged v=7 come from a report-only policy that holds only img-src, without `https:` and with named
# PostHog hosts. Reports tagged v=5 came from one that kept `https://*.posthog.com`, so reusing 5 would mix the two.
# Reports tagged v=6 came from a report-only policy for style-src and font-src, so a new policy must take another
# version.
IMG_SRC_SHADOW_REPORT_VERSION = "7"


def narrowed_app_policy(csp_parts: list[str], replacements: dict[str, list[str]]) -> list[str]:
    """The app policy with the wildcard hosts of each directive named in `replacements` swapped for
    the sources given there. Every other directive and source passes through unchanged.

    The wildcards admit every PostHog subdomain. The ingestion hosts among them serve any project's
    remote config as a script, so an injected tag could load code from a project an attacker owns.
    """
    narrowed = []
    for part in csp_parts:
        name, *sources = part.split()
        if name in replacements:
            # A replacement source can repeat one the directive already names.
            kept = dict.fromkeys([*(s for s in sources if s not in _WILDCARD_SOURCES), *replacements[name]])
            part = " ".join([name, *kept])
        narrowed.append(part)
    return narrowed


def dev_connect_sources() -> list[str]:
    """The `connect-src` sources that only a local or test run needs."""
    sources = []
    if settings.DEBUG or settings.TEST:
        sources.append("ws://localhost:8234")
    if settings.DEBUG and settings.DEV_CODE_INSPECTOR:
        # Port 5678 is the opt-in code-inspector-plugin server in frontend/vite.config.mts. The
        # click-to-source request goes to it, and the policy refuses that request without this source.
        sources.append("http://localhost:5678")
    if settings.DEBUG:
        # "Sign in with PostHog cloud" runs only under DEBUG (see `login_required` in
        # posthog/views.py), and its token request and API calls go to the cloud region from
        # the browser. Cloud pages already admit these hosts through `https://*.posthog.com`.
        sources.extend(CLOUD_OAUTH_REGION_HOSTS)
    return sources


def app_bundle_origin() -> str:
    js_url = urlsplit(settings.JS_URL)
    return f"{js_url.scheme}://{js_url.netloc}" if js_url.scheme and js_url.netloc else ""


def img_src_shadow_policy(csp_parts: list[str]) -> list[str]:
    """The app policy's img-src without its `https:` scheme source and with `https://*.posthog.com` swapped for
    named PostHog hosts, to send as a report-only policy of its own.

    `https:` admits an image from any host, and the wildcard admits one from any PostHog host, so the named hosts
    beside them never decide a load. Without them, each image from an unnamed host reports, which lists the hosts
    to name, and the images users supply, before either source can go. The policy names no other directive, so it
    restricts nothing else.
    """
    # The app's own images load from its bundle. posthog-js can load the toolbar on an app page, and the toolbar's
    # files sit under /static/ on the posthog-js host.
    named_hosts = [source for source in (app_bundle_origin(), f"{POSTHOG_JS_CLOUD_HOST}/static/") if source]
    named = narrowed_app_policy(csp_parts, {"img-src": named_hosts})
    return [" ".join(s for s in part.split() if s != "https:") for part in named if part.split()[0] == "img-src"]


class CSPMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        nonce = generate_random_token(16)
        request.csp_nonce = nonce

        # nonce must be added to request (above) before generating response
        response = self.get_response(request)

        content_type = response.get("Content-Type", "")
        # csp headers only matter on html documents, so for defense in depth, add strong csp to all other requests
        if "text/html" not in content_type:
            response.headers["Content-Security-Policy"] = "default-src 'none'"
            return response

        if request.path == REPLAY_PLAYER_FRAME_PATH:
            # rrweb's own iframe is on about:blank, and a frame on a local scheme inherits its
            # parent's policy wholesale. Mounting rrweb inside this document rather than the app's
            # makes this policy the one a recorded page is judged against.
            #
            # Recorded pages load whatever they loaded when recorded, so the media directives are
            # open on purpose. Scripts are the exception: rrweb sandboxes its frame without
            # allow-scripts, so nothing recorded ever executes, and 'none' states that rather than
            # leaving it to the sandbox attribute alone.
            #
            # No report-uri: violations here describe a customer's site, not ours.
            #
            # frame-ancestors stays open because shared and embedded recordings put the app itself
            # in a customer's page, which makes this frame's ancestor chain cross-origin. The
            # document holds no data and cannot be scripted into cross-origin, so framing it
            # elsewhere yields a blank page.
            response.headers["Content-Security-Policy"] = "; ".join(
                [
                    "default-src 'none'",
                    "script-src 'none'",
                    "style-src * 'unsafe-inline' data: blob:",
                    "img-src * data: blob:",
                    "font-src * data: blob:",
                    "media-src * data: blob:",
                    "connect-src *",
                    "frame-src *",
                    "child-src *",
                    "form-action 'none'",
                    "base-uri 'none'",
                    "frame-ancestors *",
                ]
            )
            return response

        # With the admin portal off, Django admin is not mounted and `/admin/` reaches the app catch-all.
        # Choosing the admin policy by path alone would then enforce it on the app, and it has no
        # connect-src, so the app's own analytics and feature flag requests are refused.
        is_admin_view = getattr(settings, "ADMIN_PORTAL_ENABLED", False) and request.path.startswith("/admin/")
        if is_admin_view:
            admin_bundle_origin = ""
            if request.path in ADMIN_BUNDLE_PATHS and getattr(response, "admits_admin_bundle", False):
                bundle_url = urlsplit(settings.JS_URL)
                if bundle_url.scheme in ("http", "https") and bundle_url.netloc:
                    admin_bundle_origin = f"{bundle_url.scheme}://{bundle_url.netloc}"
            csp_parts = [
                "default-src 'self'",
                f"style-src 'self' 'unsafe-inline' {admin_bundle_origin}".rstrip(),
                f"script-src 'self' 'nonce-{nonce}' {admin_bundle_origin}".rstrip(),
                "font-src data: https://fonts.gstatic.com",
                # Without this the directive falls back to `default-src 'self'`, which drops the
                # `data:` icons Django admin and our own admin pages render, and the `blob:` images
                # the admin tools build client-side. Neither can execute, and this policy is
                # enforced for every staff member, so the fallback was breaking admin pages
                # outright.
                "img-src 'self' data: blob:",
                "worker-src 'none'",
                "child-src 'none'",
                "object-src 'none'",
                "frame-ancestors 'none'",
                "manifest-src 'none'",
                # used by the error page
                "frame-src https://posthog.com",
                "base-uri 'self'",
            ]
            if admin_bundle_origin and settings.DEBUG:
                websocket_origin = admin_bundle_origin.replace("https://", "wss://").replace("http://", "ws://")
                csp_parts.append(f"connect-src 'self' {admin_bundle_origin} {websocket_origin}")

            admin_report_endpoint = csp_report_endpoint()
            if admin_report_endpoint:
                # Without a distinct_id the report endpoint mints a new one for every report, so a
                # single staff session reads as a crowd of users.
                user = getattr(request, "user", None)
                distinct_id = getattr(user, "distinct_id", None) if user is not None and user.is_authenticated else None
                reporting_endpoint = (
                    csp_report_endpoint(distinct_id=distinct_id) if distinct_id else admin_report_endpoint
                )
                # The policy has no `report-to` directive. The app policy below gives the reason.
                csp_parts.append(f"report-uri {reporting_endpoint}")
                # Browsers only deliver crash reports to the endpoint named `default`.
                response.headers["Reporting-Endpoints"] = f'default="{reporting_endpoint}"'
            response.headers["Content-Security-Policy"] = "; ".join(csp_parts)
        elif "Content-Security-Policy" in response.headers:
            # The view picked this policy for this document: a canvas artifact and the draft canvas
            # sandbox document run untrusted code, and the workflow asset endpoint sandboxes
            # captured email HTML. The app policy would drop that sandbox and impose a
            # frame-ancestors list the app's own origin does not match. Adding it report-only is no
            # better, because these documents never aim to satisfy it, so each load would report a
            # violation of a policy we chose not to apply.
            return response
        else:
            resource_url = "https://*.posthog.com"
            # Enforced even where the rest of the policy is report-only, because this directive is
            # what admits these origins: a frame-ancestors directive makes browsers ignore
            # X-Frame-Options, which names only our own origin.
            # `'self'` lets the app show one of its own pages in a frame, such as a PostHog object
            # cited in a task's Artifacts tab. It stays out of app_frame_ancestor_sources(), because
            # the canvas sandbox document on the user-content origin shares that list.
            frame_ancestors = f"frame-ancestors 'self' {' '.join(app_frame_ancestor_sources())}"
            bundle_origin = app_bundle_origin()
            if settings.DEBUG or settings.TEST:
                # A devbox serves Vite from its Coder host, not localhost, so JS_URL names it.
                resource_url = " ".join(dict.fromkeys(filter(None, ["http://localhost:8234", bundle_origin])))
            elif settings.SITE_URL.endswith(".dev.posthog.dev"):
                resource_url = "https://*.dev.posthog.dev"

            connect_debug_url = " ".join(dev_connect_sources())
            object_storage_source = object_storage_upload_source()
            # The image exporter renders replay exports in the bare /exporter document, and a frame of
            # that render calls eval. 'report-sample' puts the first 40 characters of the evaluated
            # code in each script-src report, which identifies the code behind those reports. A sample
            # can carry page code to the report endpoint, so no other document asks for one, and that
            # includes the shared page at /exporter/<token>.
            report_sample = " 'report-sample'" if request.path == "/exporter" else ""
            # Only the auth documents run the WorkOS Radar signals script, which posts to the WorkOS
            # API from our page. WorkOS serves the script itself, so no other document trusts it.
            is_auth_document = bool(AUTH_DOCUMENT_PATHS.fullmatch(request.path))
            radar_script_src = " https://js.workos.com/radar/" if is_auth_document else ""
            radar_connect_src = " https://api.workos.com" if is_auth_document else ""
            other_region_connect_src = other_region_precheck_connect_source(request.path)
            csp_parts = [
                # Firefox checks <link rel="modulepreload"> against default-src instead of script-src,
                # so without the bundle host it refuses the preloads index.html emits for the boot
                # chain. Every preload href starts with JS_URL, so its origin is the one host needed.
                # The fetch directives below each set their own sources, so only a load a browser
                # cannot map to one of them falls back to this list.
                f"default-src 'self' {bundle_origin}".rstrip(),
                f"style-src 'self' 'unsafe-inline' {resource_url} https://fonts.googleapis.com",
                # 'wasm-unsafe-eval' permits WebAssembly compilation and nothing else. It is not
                # 'unsafe-eval': it does not permit eval() or the Function constructor. Compiling a
                # module still requires calling WebAssembly.instantiate from JavaScript, so it grants
                # nothing to an attacker who cannot already run script, and nothing further to one who
                # can. Session replay decompresses snapshots with snappy-wasm and the HogQL editor
                # parses with a WebAssembly build, so both break without it.
                #
                # Stripe, Turnstile and Unlayer are the scripts we cannot serve ourselves: each vendor
                # requires the file to load from their own origin, so the flag-font trick of shipping
                # a copy does not apply. `loadStripe` injects js.stripe.com for the payment entry
                # modal, the signup captcha loads the Turnstile API, and `react-email-editor` injects
                # editor.unlayer.com/embed.js for the email templater. `frame-src 'self' https:`
                # already admits the iframes each one opens, and none produced a connect-src
                # violation while this policy was report-only, so their API calls run inside those
                # frames rather than from our page. Unlayer bears that out: embed.js is the only
                # unlayer URL this policy has ever reported, because the editor itself runs in a
                # frame that carries its own policy rather than ours.
                #
                # Unlayer is pinned to a path rather than the host, because react-email-editor
                # hardcodes that one URL and we do not pass its `scriptUrl` prop. A source path is
                # matched against the URL path alone, so the `?2` the library appends does not
                # defeat it. The cost is that a version bump which moves the file needs this line
                # updated, or the editor stops loading.
                f"script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval'{report_sample} {resource_url} https://*.i.posthog.com https://js.stripe.com https://challenges.cloudflare.com https://editor.unlayer.com/embed.js{radar_script_src}",
                # A data: font cannot execute script, and this directive governs font loading only,
                # so the token widens nothing else. It also carries nothing out: a data: URL makes
                # no request, which is what the CSS-injection attacks on this directive need. The
                # `data:` refusal in the worker-src note below is a different case, because a
                # worker body is code.
                f"font-src 'self' data: {resource_url} https://app-static.eu.posthog.com https://app-static-prod.posthog.com https://fonts.gstatic.com",
                # `blob:` grants nothing to an attacker who cannot already run script, because only
                # script can mint a blob URL, and a worker started from one inherits this policy
                # rather than escaping it. The ServiceWorker spec rejects `blob:` on its own, so
                # this cannot register a persistent worker either.
                #
                # The reasoning holds only while every blob worker body is a compile-time constant.
                # `no-dynamic-worker-body` in .semgrep/rules/security checks first-party code for
                # that. It follows an object URL or a `data:` URL into a worker constructor through
                # the assignments in one function, so it catches the shapes we write rather than
                # every possible one.
                #
                # posthog-js builds its rrweb recorder worker from a blob, and PixiJS builds two
                # ImageBitmap workers the same way. Do not add `data:`: the recorder falls back to a
                # data URL only when blob fails, so allowing blob stops those attempts.
                "worker-src 'self' blob:",
                "child-src 'none'",
                "object-src 'none'",
                # `'self'` carries the PostHog AI onboarding videos under /static/. Max hands-free
                # needs the other two: it primes playback with a silent `data:` clip, then plays
                # the TTS response from a blob URL. None of the three can execute, because
                # media-src governs <audio> and <video> only.
                "media-src 'self' data: blob: https://res.cloudinary.com",
                # `https:` is here for the OAuth authorize page, which renders an application's icon
                # from a URL its registrant supplied. There is no allowlist that covers those, so
                # until we serve them ourselves the directive has to accept any host.
                #
                # The named origins below are the set we actually load images from, and `https:`
                # makes them redundant. They stay so that removing `https:` is a one-line change
                # rather than an archaeology exercise. On cloud, the v=7 report-only policy below
                # reports each image that only `https:` or the PostHog wildcard admits.
                #
                # Do not promote this to an enforced header as-is. An open `img-src` is an
                # exfiltration channel: an attacker who injects markup but cannot run script still
                # gets a beacon out through an image URL.
                # `blob:` is not part of that exfiltration surface: only script already running on
                # the page can mint a blob URL, and an image cannot execute, so it grants strictly
                # less than the `worker-src blob:` note below. Image upload previews, replay and the
                # SQL editor all render blob URLs, so they lose their images without it.
                f"img-src 'self' data: blob: https: {resource_url} https://posthog.com https://www.gravatar.com https://res.cloudinary.com https://platform.slack-edge.com https://raw.githubusercontent.com",
                frame_ancestors,
                f"connect-src 'self' https://www.posthogstatus.com {resource_url} {connect_debug_url} https://raw.githubusercontent.com/PostHog/terminal-assets/ {object_storage_source}{radar_connect_src}{other_region_connect_src}",
                # https: lets heatmaps frame a customer's site. 'self' is for the replay player
                # frame, whose document is same-origin: an http origin does not match https:.
                "frame-src 'self' https:",
                "manifest-src 'self'",
                "base-uri 'self'",
                # form-action has no default-src fallback, so leaving it unset lets an injected
                # form post anywhere. Every form we serve targets a same-origin path, but Chromium
                # judges each hop of the redirect chain too, and reports the original action rather
                # than the hop that failed. Exiting impersonation posts to /logout, which redirects
                # into /admin/, and AdminOAuth2Middleware sends that on to Google because
                # restore_original_login() flushes the session holding the admin verification. So
                # without this origin a staff logout is cancelled with nothing shown to the user.
                "form-action 'self' https://accounts.google.com",
            ]
            if is_embeddable_document(request.path):
                # Customers frame these documents on their own sites, and no list of ancestors can
                # name every such site. In an enforced policy the directive stops the document from
                # rendering in the customer's page. In a report-only policy it only sends a report
                # for each embed. Chrome cuts the document URL of that report to the origin, so it
                # looks the same as a report from an app page that the browser blocks in a frame.
                csp_parts.remove(frame_ancestors)

            # The hosts and the config token below belong to PostHog Cloud, so self-hosted installs, E2E
            # runs and the dev environment keep the wildcards. A load from a PostHog host that is not
            # listed here therefore fails only in production.
            narrowed = is_cloud() and resource_url == "https://*.posthog.com" and not settings.E2E_TESTING
            shadows: dict[str, list[str]] = {}
            if narrowed:
                bundle = [bundle_origin] if bundle_origin else []
                agent_proxy_url = settings.TASKS_AGENT_PROXY_PUBLIC_URL
                agent_proxy = (
                    [urlsplit(agent_proxy_url)._replace(path="", query="", fragment="").geturl()]
                    if agent_proxy_url
                    else []
                )
                csp_parts = narrowed_app_policy(
                    csp_parts,
                    {
                        # posthog-js loads its extensions from /static/ and our project's remote config. The
                        # config path names our token because the same path serves every project's config.
                        "script-src": [
                            *bundle,
                            f"{POSTHOG_JS_CLOUD_HOST}/static/",
                            f"{POSTHOG_JS_CLOUD_HOST}/array/{POSTHOG_JS_CLOUD_TOKEN}/config.js",
                        ],
                        # liveEventsHostOrigin() in the frontend streams from live.<region host>.
                        "connect-src": [
                            *bundle,
                            POSTHOG_JS_CLOUD_HOST,
                            f"https://live.{urlsplit(settings.SITE_URL).hostname}",
                            # publicWebhooksHostOrigin() in the frontend posts source-webhook tests and manual
                            # workflow triggers to webhooks.<region host>.
                            f"https://webhooks.{urlsplit(settings.SITE_URL).hostname}",
                            # The onboarding adblock check probes the region's ingestion host.
                            f"{get_api_host()}/decide/",
                            # The canvas bridge posts each ph.capture() event to the region's capture endpoint.
                            f"{get_api_host()}/i/v0/e/",
                            # A task run's live stream, when the server hands out the region's agent-proxy.
                            *agent_proxy,
                        ],
                        # The app's stylesheets and fonts load from its bundle. posthog-js can load the toolbar on
                        # an app page, and the toolbar loads its stylesheet and fonts from beside its script under
                        # /static/. font-src already names both regions' bundle hosts, and it takes the bundle
                        # here too so that fonts follow JS_URL as scripts and stylesheets do.
                        #
                        # Production is the first place these two lists apply. A host they miss leaves the page
                        # without its styles or fonts and shows the user no error.
                        "style-src": [*bundle, f"{POSTHOG_JS_CLOUD_HOST}/static/"],
                        "font-src": [*bundle, f"{POSTHOG_JS_CLOUD_HOST}/static/"],
                    },
                )
                shadows = {IMG_SRC_SHADOW_REPORT_VERSION: img_src_shadow_policy(csp_parts)}

            user = getattr(request, "user", None)
            distinct_id = getattr(user, "distinct_id", None) if user is not None and user.is_authenticated else None

            report_params: dict[str, str] = {"v": NARROWED_APP_POLICY_REPORT_VERSION} if narrowed else {}
            report_uri = csp_report_endpoint(**report_params)
            # A report body never names the person or the session, and a crash report arrives after the
            # tab already died, so only the URL can carry them. Without them, the report endpoint mints a
            # random id for each, and the report never joins the person's recording.
            identity: dict[str, str] = {}
            if distinct_id:
                identity["distinct_id"] = distinct_id

            session_id = posthog_js_session_id(request, report_uri) if report_uri else None
            if session_id:
                identity["session_id"] = session_id

            if report_uri:
                report_endpoint = csp_report_endpoint(**report_params, **identity) if identity else report_uri
                # The policy has no `report-to` directive, even though CSP3 marks `report-uri` as
                # deprecated. While a policy names `report-to`, browsers ignore its `report-uri` and
                # send reports only through the Reporting API. That API drops violations raised in
                # about:blank and srcdoc frames, because those documents inherit this policy but not
                # the Reporting-Endpoints header. Without `report-to`, browsers send those violations
                # to `report-uri`.
                csp_parts.append(f"report-uri {report_endpoint}")
                # Browsers only deliver crash reports to the endpoint named `default`.
                response.headers["Reporting-Endpoints"] = f'default="{report_endpoint}"'
            header_name = app_csp_header_name(request.path)
            response.headers[header_name] = "; ".join(csp_parts)
            for version, shadow_parts in shadows.items():
                shadow_params = {"v": version, **identity}
                shadow_uri = csp_report_endpoint(**shadow_params)
                if shadow_uri:
                    # One header can carry several policies separated by commas, and the browser checks
                    # each on its own. On a report-only document each shadow joins the app policy there.
                    shadow = "; ".join([*shadow_parts, f"report-uri {shadow_uri}"])
                    reported = response.headers.get("Content-Security-Policy-Report-Only")
                    response.headers["Content-Security-Policy-Report-Only"] = (
                        f"{reported}, {shadow}" if reported else shadow
                    )
            if header_name == "Content-Security-Policy-Report-Only" and not is_embeddable_document(request.path):
                # Django owns this header. A responseHeadersPolicy on the Contour ingress replaces
                # it, and with it the enforced app policy above, so the ingress must not set one.
                response.headers["Content-Security-Policy"] = frame_ancestors

        return response
