import os
import re
import gzip
import json
import time
import uuid
import zlib
import base64
import string
import asyncio
import hashlib
import secrets
import datetime
import datetime as dt
import ipaddress
import dataclasses
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from enum import Enum
from functools import lru_cache, wraps
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Literal, Optional, Union, cast
from urllib.parse import unquote, urljoin, urlparse
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.core.cache import cache
from django.db import ProgrammingError, models
from django.db.models.functions import Coalesce
from django.db.utils import DatabaseError
from django.http import HttpRequest, HttpResponse
from django.template.loader import get_template
from django.urls import URLPattern, re_path
from django.utils import timezone
from django.utils.cache import patch_cache_control

import pytz
import orjson
import lzstring
import structlog
import posthoganalytics
from asgiref.sync import async_to_sync, sync_to_async
from celery.result import AsyncResult
from celery.schedules import crontab
from dateutil import parser
from dateutil.relativedelta import relativedelta
from opentelemetry import trace
from prometheus_client import Histogram
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.utils.encoders import JSONEncoder

from posthog.cloud_utils import get_cached_instance_license, is_cloud
from posthog.constants import POSTHOG_JS_CLOUD_HOST, POSTHOG_JS_CLOUD_TOKEN, AvailableFeature
from posthog.dataclasses import frozen
from posthog.exceptions import RequestParsingError, UnspecifiedCompressionFallbackParsingError
from posthog.exceptions_capture import capture_exception
from posthog.git import get_git_branch, get_git_commit_short
from posthog.metrics import KLUDGES_COUNTER
from posthog.redis import get_celery_broker_client, get_client
from posthog.run_mode import run_mode
from posthog.security.url_validation import has_ambiguous_authority
from posthog.stable_chunks import stable_chunks_for_request

from products.feature_flags.backend.persisted_flags import get_dynamic_persisted_feature_flags

tracer = trace.get_tracer(__name__)

# Cardinality is bounded because every render_template caller passes a literal template
# name, so each template adds one series per auth state.
TEMPLATE_CONTEXT_DURATION_HISTOGRAM = Histogram(
    "posthog_template_context_duration_seconds",
    "Time spent building the SPA template context (get_context_for_template).",
    labelnames=["template_name", "authenticated"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser

    from rest_framework.serializers import Serializer

    from posthog.models import Organization, Team, User

    from products.dashboards.backend.facade.contracts import AppliedDashboard
    from products.feature_flags.backend.sdk_cache_provider import HyperCacheFlagProvider
    from products.product_analytics.backend.facade.contracts import InsightVariableDefinition

DATERANGE_MAP = {
    "second": datetime.timedelta(seconds=1),
    "minute": datetime.timedelta(minutes=1),
    "hour": datetime.timedelta(hours=1),
    "day": datetime.timedelta(days=1),
    "week": datetime.timedelta(weeks=1),
    "month": datetime.timedelta(days=31),
}
ANONYMOUS_REGEX = r"^([a-z0-9]+\-){4}([a-z0-9]+)$"
UUID_REGEX = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

DEFAULT_DATE_FROM_DAYS = 7

logger = structlog.get_logger(__name__)

# https://stackoverflow.com/questions/4060221/how-to-reliably-open-a-file-in-the-same-directory-as-a-python-script
__location__ = os.path.realpath(os.path.join(os.getcwd(), os.path.dirname(__file__)))


# C0 controls anywhere, and a leading space: characters URL parsers strip or drop before reading the authority.
_URL_CONTROL_CHARS = re.compile(r"^[\x00-\x20]|[\x00-\x1f]")


class PotentialSecurityProblemException(Exception):
    """
    When providing an absolutely-formatted URL
    we will not provide one that has an unexpected hostname
    because an attacker might use that to redirect traffic somewhere *bad*
    """

    pass


def absolute_uri(url: Optional[str] = None) -> str:
    """
    Returns an absolutely-formatted URL based on the `SITE_URL` config.

    If the provided URL is already absolutely formatted
    it does not allow anything except the hostname of the SITE_URL config
    """
    if not url:
        return settings.SITE_URL

    if has_ambiguous_authority(url):
        raise PotentialSecurityProblemException(f"It is forbidden to provide an absolute URI using {url}")

    # urlparse and urljoin drop tabs and newlines and strip leading control characters and
    # spaces, so the value they resolve can differ from the one checked below.
    if _URL_CONTROL_CHARS.search(url):
        raise PotentialSecurityProblemException(f"It is forbidden to provide an absolute URI using {url}")

    provided_url = urlparse(url)
    if provided_url.hostname and provided_url.scheme:
        site_url = urlparse(settings.SITE_URL)
        if (
            site_url.hostname != provided_url.hostname
            or site_url.port != provided_url.port
            or site_url.scheme != provided_url.scheme
        ):
            raise PotentialSecurityProblemException(f"It is forbidden to provide an absolute URI using {url}")
        return urljoin(settings.SITE_URL.rstrip("/") + "/", url.lstrip("/"))

    relative_url = url.lstrip("/")
    # A relative value must stay on SITE_URL: anything still carrying an authority after the
    # slashes are stripped would be read by urljoin as a protocol-relative URL.
    if urlparse(relative_url).netloc:
        raise PotentialSecurityProblemException(f"It is forbidden to provide an absolute URI using {url}")

    return urljoin(settings.SITE_URL.rstrip("/") + "/", relative_url)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class DayRange:
    start: datetime.datetime
    end: datetime.datetime

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"DayRange start must not be after end: start={self.start}, end={self.end}")


def get_previous_day(at: Optional[datetime.datetime] = None) -> DayRange:
    """
    Returns the start and end of the preceding day.
    `at` is the datetime to use as a reference point.
    """

    if not at:
        at = timezone.now()

    period_end: datetime.datetime = datetime.datetime.combine(
        at - datetime.timedelta(days=1),
        datetime.time.max,
        tzinfo=ZoneInfo("UTC"),
    )  # end of the previous day

    period_start: datetime.datetime = datetime.datetime.combine(
        period_end,
        datetime.time.min,
        tzinfo=ZoneInfo("UTC"),
    )  # start of the previous day

    return DayRange(start=period_start, end=period_end)


def get_current_day(at: Optional[datetime.datetime] = None) -> DayRange:
    """
    Returns the start and end of the current day.
    `at` is the datetime to use as a reference point.
    """

    if not at:
        at = timezone.now()

    period_end: datetime.datetime = datetime.datetime.combine(
        at,
        datetime.time.max,
        tzinfo=ZoneInfo("UTC"),
    )  # end of the reference day

    period_start: datetime.datetime = datetime.datetime.combine(
        period_end,
        datetime.time.min,
        tzinfo=ZoneInfo("UTC"),
    )  # start of the reference day

    return DayRange(start=period_start, end=period_end)


def relative_date_parse_with_delta_mapping(
    input: str,
    timezone_info: ZoneInfo,
    *,
    always_truncate: bool = False,
    human_friendly_comparison_periods: bool = False,
    now: Optional[datetime.datetime] = None,
    increase: bool = False,
    team_week_start_day: Optional[int] = 0,
) -> tuple[datetime.datetime, Optional[dict[str, int]], str | None]:
    """
    Returns the parsed datetime, along with the period mapping - if the input was a relative datetime string.

    :increase controls whether to add relative delta to the current time or subtract
        Should later control this using +/- infront of the input regex
    """
    try:
        try:
            # This supports a few formats, but we primarily care about:
            # YYYY-MM-DD, YYYY-MM-DD[T]hh:mm, YYYY-MM-DD[T]hh:mm:ss, YYYY-MM-DD[T]hh:mm:ss.ssssss
            # (if a timezone offset is specified, we use it, otherwise we assume project timezone)
            parsed_dt = parser.isoparse(input)
        except ValueError:
            # Fallback to also parse dates without zero-padding, e.g. 2021-1-1 - parser.isoparse doesn't support this
            parsed_dt = datetime.datetime.strptime(input, "%Y-%m-%d")
    except ValueError:
        pass
    else:
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=timezone_info)
        else:
            parsed_dt = parsed_dt.astimezone(timezone_info)
        return parsed_dt, None, None

    regex = r"\-?(?P<number>[0-9]+)?(?P<kind>[hdwmqysHDWMQY])(?P<position>Start|End)?"
    match = re.search(regex, input)
    parsed_dt = (now or dt.datetime.now()).astimezone(timezone_info)
    delta_mapping: dict[str, int] = {}
    if not match:
        return parsed_dt, delta_mapping, None

    match_group_dict = match.groupdict()

    delta_mapping = get_delta_mapping_for(
        **match_group_dict,
        human_friendly_comparison_periods=human_friendly_comparison_periods,
    )

    if match_group_dict["kind"] == "w":
        weekday_index = get_weekday_index(team_week_start_day, timezone_info, now)
        if match_group_dict["position"] == "Start":
            parsed_dt -= datetime.timedelta(days=weekday_index)
        elif match_group_dict["position"] == "End":
            days_to_add = 6 - weekday_index
            parsed_dt += datetime.timedelta(days=days_to_add)

    if increase:
        parsed_dt += relativedelta(**delta_mapping)  # type: ignore
    else:
        parsed_dt -= relativedelta(**delta_mapping)  # type: ignore

    if match_group_dict["kind"] == "q":
        # Quarter boundaries depend on the resulting month, so they can't be expressed
        # as a static delta mapping like mStart/yStart — snap after applying the delta
        quarter_start_month = ((parsed_dt.month - 1) // 3) * 3 + 1
        if match_group_dict["position"] == "Start":
            parsed_dt += relativedelta(month=quarter_start_month, day=1)
        elif match_group_dict["position"] == "End":
            parsed_dt += relativedelta(month=quarter_start_month + 2, day=31)

    if always_truncate:
        # Truncate to the start of the hour for hour-precision datetimes, to the start of the day for larger intervals
        # TODO: Remove this from this function, this should not be the responsibility of it
        if "hours" in delta_mapping:
            parsed_dt = parsed_dt.replace(minute=0, second=0, microsecond=0)
        else:
            parsed_dt = parsed_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return parsed_dt, delta_mapping, match.group("position") or None


def get_weekday_index(
    team_week_start_day: Optional[int], timezone_info: ZoneInfo, now: Optional[datetime.datetime]
) -> int:
    # We default to 0 for None cases
    start_day = team_week_start_day or 0
    current_dt = (now or dt.datetime.now()).astimezone(timezone_info)
    if start_day == 1:
        return current_dt.weekday()
    # Start day should either be 0 or 1, but in the case where its more than 1 we will default to 0
    # Get the weekday index using iso date (Monday=1, Sunday=7)
    weekday_index = current_dt.isoweekday()
    # Should return 0 if week start day is sunday, we also default to sunday
    if weekday_index == 7:
        return 0
    else:
        return weekday_index


def get_delta_mapping_for(
    *,
    kind: str,
    number: Optional[str] = None,
    position: Optional[str] = None,
    human_friendly_comparison_periods: bool = False,
) -> dict[str, int]:
    delta_mapping: dict[str, int] = {}

    if kind == "h":
        if number:
            delta_mapping["hours"] = int(number)
        if position == "Start":
            delta_mapping["minute"] = 0
            delta_mapping["second"] = 0
            delta_mapping["microsecond"] = 0
        elif position == "End":
            delta_mapping["minute"] = 59
            delta_mapping["second"] = 59
            delta_mapping["microsecond"] = 999999
    elif kind == "d":
        if number:
            delta_mapping["days"] = int(number)
        if position == "Start":
            delta_mapping["hour"] = 0
            delta_mapping["minute"] = 0
            delta_mapping["second"] = 0
            delta_mapping["microsecond"] = 0
        elif position == "End":
            delta_mapping["hour"] = 23
            delta_mapping["minute"] = 59
            delta_mapping["second"] = 59
            delta_mapping["microsecond"] = 999999
    elif kind == "w":
        if number:
            delta_mapping["weeks"] = int(number)
    elif kind == "m":
        if number:
            if human_friendly_comparison_periods:
                delta_mapping["weeks"] = 4
            else:
                delta_mapping["months"] = int(number)
        if position == "Start":
            delta_mapping["day"] = 1
        elif position == "End":
            delta_mapping["day"] = 31
    elif kind == "M":
        if number:
            delta_mapping["minutes"] = int(number)
    elif kind == "s":
        if number:
            delta_mapping["seconds"] = int(number)
    elif kind == "q":
        if number:
            if human_friendly_comparison_periods:
                # 13 whole weeks keeps weekdays aligned when comparing to the previous quarter
                delta_mapping["weeks"] = 13 * int(number)
            else:
                delta_mapping["months"] = 3 * int(number)
    elif kind == "y":
        if number:
            if human_friendly_comparison_periods:
                delta_mapping["weeks"] = 52
            else:
                delta_mapping["years"] = int(number)
        if position == "Start":
            delta_mapping["month"] = 1
            delta_mapping["day"] = 1
        elif position == "End":
            delta_mapping["day"] = 31

    return delta_mapping


def relative_date_parse(
    input: str,
    timezone_info: ZoneInfo,
    *,
    always_truncate: bool = False,
    human_friendly_comparison_periods: bool = False,
    now: Optional[datetime.datetime] = None,
    increase: bool = False,
    team_week_start_day: Optional[int] = None,
) -> datetime.datetime:
    return relative_date_parse_with_delta_mapping(
        input,
        timezone_info,
        always_truncate=always_truncate,
        human_friendly_comparison_periods=human_friendly_comparison_periods,
        now=now,
        increase=increase,
        team_week_start_day=team_week_start_day,
    )[0]


def pluralize(count: int, singular: str, plural: str | None = None) -> str:
    if plural is None:
        plural = singular + "s"
    return f"{count} {singular if count == 1 else plural}"


def ordinal(number: int) -> str:
    """English ordinal of a whole number, such as "1st", "12th" or "22nd"."""
    if 11 <= number % 100 <= 13:
        return f"{number}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def human_list(items: Sequence[str]) -> str:
    """Join iterable of strings into a human-readable list ("a, b, and c").
    Uses the Oxford comma only when there are at least 3 items."""
    if len(items) < 3:
        return " and ".join(items)
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def get_js_url(request: HttpRequest) -> str:
    """
    As the web app may be loaded from a non-localhost url (e.g. from the worker container calling the web container)
    it is necessary to set the JS_URL host based on the calling origin.
    """
    from urllib.parse import urlparse

    from django.http.request import split_domain_port

    parsed = urlparse(settings.JS_URL)
    if settings.DEBUG and parsed.hostname == "localhost" and not request.is_secure():
        # Rewrite the JS_URL hostname to match the request origin so the browser
        # can reach the Vite dev server when accessed via a non-localhost address
        # (e.g. from a Docker container or remote host). Skipped when the request
        # is HTTPS (e.g. ngrok) — browsers exempt localhost from mixed-content blocking,
        # so keeping http://localhost:8234 lets the browser load Vite assets directly.
        # split_domain_port keeps IPv6 hosts wrapped in brackets so the URL stays valid.
        domain, _ = split_domain_port(request.get_host())
        # nosemgrep: python.flask.security.audit.directly-returned-format-string.directly-returned-format-string
        return f"http://{domain}:{parsed.port}"
    return settings.JS_URL


@frozen
class EntryAssets:
    """Asset URLs for the <head> preload tags, relative to JS_URL."""

    css_url: str
    js_preload_urls: tuple[str, ...]
    font_url: str


NO_ENTRY_ASSETS = EntryAssets(css_url="", js_preload_urls=(), font_url="")


@lru_cache(maxsize=2)
def _resolve_entry_assets(is_authenticated: bool) -> EntryAssets:
    """
    Preloading lets the browser fetch the boot chain (entry -> App -> AuthenticatedShell chunks, or the
    login scene chunks for a logged-out page, the CSS bundle, and the Inter font, which is otherwise
    discovered only once the CSS is parsed) in parallel instead of as a waterfall.

    Reads the esbuild preload manifest (see writePreloadManifest in frontend/build.mjs). Returns
    empty values in debug/test mode and when no manifest exists (e.g. a Vite build, which isn't
    wired for production serving). Cached per process: manifests are immutable within a deploy.
    """
    if settings.DEBUG or settings.TEST:
        return NO_ENTRY_ASSETS
    return _read_preload_manifest(
        os.path.join(settings.BASE_DIR, "frontend", "dist", "preload-manifest.json"),
        is_authenticated,
    )


def _read_preload_manifest(manifest_path: str, is_authenticated: bool) -> EntryAssets:
    """
    Parse preload-manifest.json defensively: hints are an optimization, so any failure must
    degrade to "no hints" rather than break page rendering — but loudly, because the caller
    caches the result for the process lifetime, so a silent failure would turn the
    optimization off fleet-wide until the next deploy.
    """
    try:
        if not os.path.isfile(manifest_path):
            return NO_ENTRY_ASSETS
        with open(manifest_path) as f:
            manifest = json.load(f)
        css = manifest.get("css", "")
        font = manifest.get("font", "")
        js = manifest.get("js", [])
        session_js = manifest.get("authenticatedJs" if is_authenticated else "loggedOutJs", [])
        if not (
            isinstance(css, str) and isinstance(font, str) and isinstance(js, list) and isinstance(session_js, list)
        ):
            raise ValueError("preload manifest fields have unexpected types")
        js_urls: list[str] = []
        for url in [*js, *session_js]:
            if not isinstance(url, str):
                raise ValueError("preload manifest fields have unexpected types")
            if url not in js_urls:
                js_urls.append(url)
        return EntryAssets(css_url=css, js_preload_urls=tuple(js_urls), font_url=font)
    except Exception as e:
        logger.warning("preload_manifest_unreadable", manifest_path=manifest_path, error=str(e))
        capture_exception(e)
        return NO_ENTRY_ASSETS


APP_EVALUATION_CONTEXT = "posthog-web-app"


def app_flag_keys(definitions: list[dict[str, Any]] | None) -> list[str] | None:
    """
    The flags /flags returns for the app, which sends `evaluation_contexts: ['posthog-web-app']`
    from `loadPostHogJS.tsx`. The Python SDK evaluates locally without applying evaluation contexts, and it
    also returns disabled flags and server-only flags, which /flags never sends to a browser.
    None means the definitions have not loaded yet.
    """
    if definitions is None:
        return None
    return [definition["key"] for definition in definitions if _app_evaluates_flag(definition)]


def _app_evaluates_flag(definition: dict[str, Any]) -> bool:
    contexts = definition.get("evaluation_contexts")
    return (
        definition.get("active", True) is not False
        and definition.get("evaluation_runtime") != "server"
        and (not contexts or APP_EVALUATION_CONTEXT in contexts)
    )


@frozen
class FlagIdentity:
    """The inputs the web app sends to /flags for a signed-in user, for a local evaluation of the app's flags."""

    distinct_id: str
    person_properties: dict[str, Any]
    groups: dict[str, str]
    group_properties: dict[str, dict[str, Any]]


def flag_identity(
    user: "User",
    team: "Team | None",
    organization: "Organization | None",
    *,
    member_count: int | None = None,
    project_count: int | None = None,
) -> FlagIdentity | None:
    """
    Mirrors `userIdentity()` in `frontend/src/lib/utils/posthogIdentity.ts`, which sends these inputs to /flags.
    Local evaluation drops any flag it cannot decide from them, and decides a flag differently when they differ.
    The organization serializer computes `member_count` and `project_count`, so a caller without it leaves them
    out, and a flag that reads them stays undecided. None for a user without a distinct id, who gets no flags.
    """
    # A worker loads the user with the fields it needs, and Django reads each other field in a query of its own.
    deferred = {"distinct_id", "email", "anonymize_data", "date_joined"} & user.get_deferred_fields()
    if deferred:
        user.refresh_from_db(fields=sorted(deferred))
    if not user.distinct_id:
        return None
    groups: dict[str, str] = {}
    group_properties: dict[str, dict[str, Any]] = {}
    if team is not None:
        groups["project"] = str(team.uuid)
        group_properties["project"] = {
            "id": team.id,
            "uuid": str(team.uuid),
            "name": team.name,
            "ingested_event": team.ingested_event,
            "is_demo": team.is_demo,
            "timezone": team.timezone,
            "instance_tag": settings.INSTANCE_TAG,
        }
    if organization is not None:
        groups["organization"] = str(organization.id)
        group_properties["organization"] = {
            "id": str(organization.id),
            "name": organization.name,
            "slug": organization.slug,
            # The serializer's datetime format.
            "created_at": organization.created_at.isoformat().replace("+00:00", "Z"),
            "available_product_features": organization.available_product_features,
            **({"member_count": member_count} if member_count is not None else {}),
            **({"project_count": project_count} if project_count is not None else {}),
            "instance_tag": settings.INSTANCE_TAG,
        }
        if organization.customer_id:
            groups["customer"] = organization.customer_id
    groups["instance"] = settings.SITE_URL
    group_properties["instance"] = {"site_url": settings.SITE_URL}
    return FlagIdentity(
        distinct_id=user.distinct_id,
        person_properties={
            "email": None if user.anonymize_data else user.email,
            "joined_at": user.date_joined.isoformat(),
        },
        groups=groups,
        group_properties=group_properties,
    )


def signed_out_session_reason(request: HttpRequest) -> Optional[str]:
    """
    Why a request that carries a session cookie is still signed out, or None without the cookie.
    The app can find a user through the API straight after such a page renders, and nobody knows why yet.
    """
    if settings.SESSION_COOKIE_NAME not in request.COOKIES:
        return None
    if SESSION_KEY in request.session:
        return "user_not_resolved"
    # Auth flushes a session whose hash fails before this runs, so only the loaded row tells it apart from a miss.
    if getattr(request.session, "loaded_row", None) is None:
        return "session_not_found"
    return "session_without_user"


@tracer.start_as_current_span("template.context")
def get_context_for_template(
    template_name: str,
    request: HttpRequest,
    context: Optional[dict] = None,
    team_for_public_context: Optional["Team"] = None,
) -> dict:
    authenticated = "true" if request.user.is_authenticated else "false"
    with TEMPLATE_CONTEXT_DURATION_HISTOGRAM.labels(template_name=template_name, authenticated=authenticated).time():
        return _build_template_context(template_name, request, context, team_for_public_context)


def get_persisted_feature_flags_for_app_context() -> list[str]:
    static_keys = list(settings.PERSISTED_FEATURE_FLAGS)
    non_cloud = not is_cloud()
    if non_cloud and settings.WAREHOUSE_PERSON_PROPERTIES_ENABLED_SELF_HOSTED:
        static_keys = [*static_keys, *settings.WAREHOUSE_PERSON_PROPERTIES_PERSISTED_FEATURE_FLAGS]
    flags = get_dynamic_persisted_feature_flags(posthoganalytics.feature_flag_definitions(), static_keys)
    if non_cloud and not settings.WAREHOUSE_PERSON_PROPERTIES_ENABLED_SELF_HOSTED:
        return [flag for flag in flags if flag not in settings.WAREHOUSE_PERSON_PROPERTIES_PERSISTED_FEATURE_FLAGS]
    return flags


def _build_template_context(
    template_name: str,
    request: HttpRequest,
    context: Optional[dict],
    team_for_public_context: Optional["Team"],
) -> dict:
    if context is None:
        context = {}

    context["opt_out_capture"] = settings.OPT_OUT_CAPTURE
    context["self_capture"] = settings.SELF_CAPTURE
    context["region"] = get_instance_region()

    if settings.STRIPE_PUBLIC_KEY:
        context["stripe_public_key"] = settings.STRIPE_PUBLIC_KEY

    if settings.ORIGIN_TRIAL_TOKENS:
        context["origin_trial_tokens"] = settings.ORIGIN_TRIAL_TOKENS

    context["git_rev"] = get_git_commit_short()  # Include commit in prod for the `console.info()` message
    if settings.DEBUG and not settings.TEST:
        context["debug"] = True
        context["git_branch"] = get_git_branch()
        source_path = "src/index.tsx"
        if template_name == "exporter.html":
            source_path = "src/exporter/index.tsx"
        elif template_name == "render_query.html":
            source_path = "src/render-query/index.tsx"
        # Add vite dev scripts for development
        js_url = get_js_url(request)
        csp_nonce = getattr(request, "csp_nonce", "")
        context["vite_dev_scripts"] = f"""
        <script nonce="{csp_nonce}" type="module">
            import RefreshRuntime from '{js_url}/@react-refresh'
            RefreshRuntime.injectIntoGlobalHook(window)
            window.$RefreshReg$ = () => {{}}
            window.$RefreshSig$ = () => (type) => type
            window.__vite_plugin_react_preamble_installed__ = true
        </script>
        <!-- Vite development server -->
        <script type="module" src="{js_url}/@vite/client"></script>
        <script type="module" src="{js_url}/{source_path}"></script>"""

    if settings.E2E_TESTING:
        context["e2e_testing"] = True
        context["js_posthog_api_key"] = "phc_ex7Mnvi4DqeB6xSQoXU1UVPzAmUIpiciRKQQXGGTYQO"
        context["js_posthog_host"] = "https://internal-cf.posthog.com"
        context["js_posthog_ui_host"] = "https://us.posthog.com"

    elif settings.SELF_CAPTURE:
        # posthog-js uses this token to evaluate PostHog's own gating flags, so it must point at the
        # team the server-side bootstrap evaluates against via _build_flag_provider(). Both resolve
        # through resolve_self_flags_team() for that reason: the POSTHOG_SELF_TEAM_ID override when
        # it is set, else the dogfood-flags team that `sync_feature_flags_from_api` writes to. Do NOT
        # use the self-capture team here (posthoganalytics.api_key = most-recently-active user's
        # current_team): it drifts onto demo teams that hold no internal flags, so flags load from
        # the bootstrap and then vanish the moment posthog-js reloads them against that team.
        self_flags_team = resolve_self_flags_team()
        if self_flags_team is not None:
            context["js_posthog_api_key"] = self_flags_team.api_token
            context["js_posthog_host"] = ""  # Becomes location.origin in the frontend
        elif get_explicit_self_team_id() is None and posthoganalytics.api_key:
            # Only reachable without an override. A pinned team that does not exist leaves the token
            # unset, because sending any other team's token is the mismatch described above.
            context["js_posthog_api_key"] = posthoganalytics.api_key
            context["js_posthog_host"] = ""  # Becomes location.origin in the frontend
    else:
        context["js_posthog_api_key"] = POSTHOG_JS_CLOUD_TOKEN
        context["js_posthog_host"] = POSTHOG_JS_CLOUD_HOST
        context["js_posthog_ui_host"] = "https://us.posthog.com"

    context["js_capture_time_to_see_data"] = settings.CAPTURE_TIME_TO_SEE_DATA
    context["js_url"] = get_js_url(request)

    posthog_app_context: dict[str, Any] = {
        "persisted_feature_flags": get_persisted_feature_flags_for_app_context(),
        "anonymous": not request.user or not request.user.is_authenticated,
        "run_mode": run_mode().value,
    }

    posthog_bootstrap: dict[str, Any] = {}
    posthog_distinct_id: Optional[str] = None

    # Set the frontend app context
    # nosemgrep: api-query-param-underscore -- shipped public API param, a rename breaks clients
    if not request.GET.get("no-preloaded-app-context"):
        from posthog.api.shared import TeamPublicSerializer
        from posthog.views import preflight_check

        with tracer.start_as_current_span("template.preflight"):
            preflight_payload = json.loads(preflight_check(request).getvalue())

        posthog_app_context = {
            "current_user": None,
            "current_project": None,
            "current_team": None,
            "preflight": preflight_payload,
            "default_event_name": "$pageview",
            "switched_team": getattr(request, "switched_team", None),
            "suggested_users_with_access": getattr(request, "suggested_users_with_access", None),
            "project_access_denied": getattr(request, "project_access_denied", None),
            "commit_sha": context["git_rev"],
            "livestream_host": settings.LIVESTREAM_HOST,
            "uploaded_media_origin": settings.UPLOADED_MEDIA_PUBLIC_URL or None,
            **posthog_app_context,
        }

        if team_for_public_context:
            # This allows for refreshing shared insights and dashboards
            posthog_app_context["current_team"] = TeamPublicSerializer(
                team_for_public_context, context={"request": request}, many=False
            ).data
        elif request.user.pk:
            user = cast("User", request.user)
            if template_name == "index.html" and defers_user_app_context(request):
                # The page fetches the user's data from `app_context` while its JS loads.
                posthog_app_context["deferred"] = True
                posthog_distinct_id = user.distinct_id
            else:
                add_user_app_context(request, posthog_app_context)
                posthog_distinct_id = posthog_app_context["current_user"].get("distinct_id")
                if posthog_distinct_id:
                    # don't forcefully set distinctID, as this breaks the link for anonymous users coming from `posthog.com`.
                    posthog_bootstrap["featureFlags"] = feature_flag_bootstrap(
                        user, posthog_app_context["current_user"]
                    )

    # Merge caller-provided keys into posthog_app_context (e.g. oauth_application from the authorize view).
    # A key absent from this list never reaches `window.POSTHOG_APP_CONTEXT`, so the scene that reads it
    # silently falls back.
    for caller_key in (
        "oauth_application",
        "oauth_mcp_consent",
        "oauth_consent_access_controls_apply",
        "oauth_scope_resolution",
        "oauth_ema_issuer_consent",
        "oauth_reauthentication_required",
        "oauth_connect_setup_step",
        "toolbar_oauth_error",
    ):
        if caller_key in context:
            posthog_app_context[caller_key] = context.pop(caller_key)

    context["posthog_app_context"] = posthog_app_context

    # This allows immediate flag availability on the frontend, atleast for flags
    # that don't depend on any person properties. To get these flags, add person properties to the
    # `get_all_flags` call above.
    context["posthog_bootstrap"] = posthog_bootstrap

    context["posthog_js_uuid_version"] = settings.POSTHOG_JS_UUID_VERSION

    # Only the SPA shell references these; other templates (exporter, layout, ...) load different bundles
    if template_name == "index.html":
        is_authenticated = bool(request.user and request.user.is_authenticated)
        if not is_authenticated and (reason := signed_out_session_reason(request)):
            # Never log the path or the cookie: both can carry a credential.
            logger.info("signed_out_page_with_session_cookie", reason=reason)
        entry_assets = _resolve_entry_assets(is_authenticated)
        context["preload_css_url"] = entry_assets.css_url
        context["preload_js_urls"] = entry_assets.js_preload_urls
        context["preload_font_url"] = entry_assets.font_url
        stable_chunks = stable_chunks_for_request(request)
        if stable_chunks:
            context["stable_chunks"] = True
            context["stable_chunks_importmap"] = stable_chunks.import_map_json(
                context["js_url"], logged_out=not is_authenticated
            )
            context["preload_js_urls"] = stable_chunks.preload_urls(is_authenticated)
            if stable_chunks.eager_css_urls:
                # The stable page links its split stylesheets and loads the full one only as a fallback.
                context["preload_css_url"] = ""
                context["stable_preload_css_urls"] = stable_chunks.eager_css_urls
        # Theme for the pre-React shell (critical CSS in index.html), mirroring the app's
        # themeLogic.isDarkModeOn: anonymous pages are always light, a missing theme_mode
        # means light, and only "system" defers to prefers-color-scheme.
        user_theme_mode = (
            getattr(request.user, "theme_mode", None) if request.user and request.user.is_authenticated else None
        )
        context["boot_theme"] = user_theme_mode or "light"

    if posthog_distinct_id:
        support_secret = settings.CONVERSATIONS_HMAC_SIGNING_SECRET
        if support_secret:
            from products.conversations.backend.services.identity import (
                IDENTITY_CLAIM_MAX_AGE_SECONDS,
                canonicalize_claim_value,
                compute_identity_claim_hash,
                compute_identity_hash,
            )

            context["js_posthog_identity_distinct_id"] = posthog_distinct_id
            context["js_posthog_identity_hash"] = compute_identity_hash(
                posthog_distinct_id,
                support_secret,
            )

            # Sign the logged-in user's verified email as a claim bound to their distinct_id.
            # The widget backend trusts this attested email to bridge tickets keyed on an email
            # string (Slack, email, Zendesk), instead of the mutable person.properties.email.
            user_email = None
            if request.user and request.user.is_authenticated:
                identity_user = cast("User", request.user)
                if identity_user.is_email_verified is True:
                    user_email = identity_user.email
            if user_email:
                canonical_email = canonicalize_claim_value("email", user_email)
                expires_at = int(time.time()) + IDENTITY_CLAIM_MAX_AGE_SECONDS
                context["js_posthog_identity_claims"] = {
                    "email": {
                        "value": canonical_email,
                        "expires_at": expires_at,
                        "hash": compute_identity_claim_hash(
                            posthog_distinct_id,
                            "email",
                            canonical_email,
                            support_secret,
                            expires_at=expires_at,
                        ),
                    }
                }

    return context


DEFERRED_APP_CONTEXT_PARAM = "deferred_app_context"


def defers_user_app_context(request: HttpRequest) -> bool:
    """
    Whether the app page leaves out the user's data. The page then fetches it from `app_context` while its JS loads.
    `?deferred_app_context=0` keeps the data in the page: the app reloads with it when that fetch fails.
    """
    return request.GET.get(DEFERRED_APP_CONTEXT_PARAM) != "0"


def feature_flag_bootstrap(user: "User", current_user: dict[str, Any]) -> Optional[dict[str, Any]]:
    organization = current_user.get("organization")
    identity = flag_identity(
        user,
        user.team if current_user.get("team") else None,
        user.organization if organization else None,
        member_count=organization["member_count"] if organization else None,
        project_count=len(organization["teams"]) if organization else None,
    )
    if identity is None:
        return None
    flag_keys = app_flag_keys(posthoganalytics.feature_flag_definitions())
    # Without definitions the SDK loads them and evaluates every flag, server-only flags included.
    if flag_keys is None:
        return None
    # The SDK reads an empty list as "evaluate every flag".
    if not flag_keys:
        return {}
    with tracer.start_as_current_span("template.feature_flag_bootstrap"):
        return posthoganalytics.get_all_flags(
            identity.distinct_id,
            only_evaluate_locally=True,
            person_properties=identity.person_properties,
            groups=identity.groups,
            group_properties=identity.group_properties,
            flag_keys_to_evaluate=flag_keys,
        )


# Fields the first screen does not read. A deferred page fetches them with `stage=full` after the app boots.
FULL_STAGE_USER_FIELDS = frozenset({"is_2fa_enabled", "has_sso_enforcement"})
FULL_STAGE_TEAM_FIELDS = frozenset({"product_intents"})
FULL_STAGE_PROJECT_FIELDS = FULL_STAGE_TEAM_FIELDS

AppContextStage = Literal["inline", "boot", "full"]


def _serialize_app_context_stage(
    serializer: "Serializer", full_stage_fields: frozenset[str], stage: AppContextStage
) -> dict[str, Any]:
    if stage == "inline":
        return serializer.data

    def in_stage(name: str) -> bool:
        return (name in full_stage_fields) == (stage == "full")

    for name in list(serializer.fields):
        if not in_stage(name):
            serializer.fields.pop(name)
    # A `to_representation` hook can add a field back, such as the `shortcut_position` backfill, so filter the output too.
    return {name: value for name, value in serializer.data.items() if in_stage(name)}


def add_user_app_context(
    request: HttpRequest, posthog_app_context: dict[str, Any], stage: Literal["inline", "boot"] = "inline"
) -> None:
    """Adds the signed-in user's user, team, project and access data to the app context."""
    from posthog.api.project import ProjectSerializer
    from posthog.api.team.team_serializer import TeamSerializer
    from posthog.api.user import UserSerializer
    from posthog.models.user_home_settings import UserHomeSettings
    from posthog.user_permissions import UserPermissions

    from products.access_control.backend.facade.user_access_control import ACCESS_CONTROL_RESOURCES, UserAccessControl
    from products.tasks.backend.facade.access import get_cached_posthog_ai_access_decision

    user = cast("User", request.user)

    user_permissions = UserPermissions(user=user, team=user.team)
    user_access_control = UserAccessControl(user=user, team=user.team)
    team = user.team
    if team and not user_access_control.has_project_access:
        user.current_team = None
        user.team = None
        user.save(update_fields=["current_team"])
        user_permissions = UserPermissions(user=user, team=None)
        user_access_control = UserAccessControl(user=user, team=None)
    with tracer.start_as_current_span("template.rbac.effective"):
        effective_access: dict[str, Any] = {}
        for resource in ACCESS_CONTROL_RESOURCES:
            with tracer.start_as_current_span(f"template.rbac.effective.{resource}"):
                effective_access[resource] = user_access_control.effective_access_level_for_resource(resource)
        # Not a settings resource of its own, but a board grant must open the boards scene when dashboard access is none
        effective_access["dashboard_v2_board"] = user_access_control.effective_access_level_for_resource(
            "dashboard_v2_board"
        )
        posthog_app_context["effective_resource_access_control"] = effective_access
    with tracer.start_as_current_span("template.rbac.levels"):
        resource_access: dict[str, Any] = {}
        for resource in ACCESS_CONTROL_RESOURCES:
            with tracer.start_as_current_span(f"template.rbac.levels.{resource}"):
                access = user_access_control.access_level_for_resource(resource)
                resource_access[resource] = access.access_level if access else None
        posthog_app_context["resource_access_control"] = resource_access

    with tracer.start_as_current_span("template.user_serializer"):
        user_serialized = UserSerializer(
            request.user,
            context={
                "request": request,
                "user_permissions": user_permissions,
                "user_access_control": user_access_control,
            },
            many=False,
        )
        posthog_app_context["current_user"] = _serialize_app_context_stage(
            user_serialized, FULL_STAGE_USER_FIELDS, stage
        )

    if user.team:
        with tracer.start_as_current_span("template.team_serializer"):
            team_serialized = TeamSerializer(
                user.team,
                context={
                    "request": request,
                    "user_permissions": user_permissions,
                    "user_access_control": user_access_control,
                },
                many=False,
            )
            posthog_app_context["current_team"] = _serialize_app_context_stage(
                team_serialized, FULL_STAGE_TEAM_FIELDS, stage
            )

        with tracer.start_as_current_span("template.project_serializer"):
            project_serialized = ProjectSerializer(
                user.team.project,
                context={"request": request, "user_permissions": user_permissions},
                many=False,
            )
            posthog_app_context["current_project"] = _serialize_app_context_stage(
                project_serialized, FULL_STAGE_PROJECT_FIELDS, stage
            )
        event_info = get_default_event_info(user.team)
        posthog_app_context["default_event_name"] = event_info["default_event_name"]
        posthog_app_context["has_pageview"] = event_info["has_pageview"]
        posthog_app_context["has_screen"] = event_info["has_screen"]
        if stage == "inline":
            posthog_app_context["has_person_email"] = get_has_person_email(user.team)

        with tracer.start_as_current_span("template.posthog_ai_access"):
            try:
                posthog_ai_access = get_cached_posthog_ai_access_decision(user, user.team.organization).allowed
            except Exception as error:
                capture_exception(error)
                posthog_ai_access = False
            posthog_app_context["posthog_ai_access"] = posthog_ai_access

        with tracer.start_as_current_span("template.user_home_settings"):
            home_settings = UserHomeSettings.objects.filter(team=user.team, user=user).first()
            posthog_app_context["homepage"] = (home_settings.homepage or None) if home_settings else None


def full_stage_user_app_context(request: HttpRequest) -> dict[str, Any]:
    """The app context fields that `add_user_app_context` leaves out of the boot stage."""
    from posthog.api.project import ProjectSerializer
    from posthog.api.team.team_serializer import TeamSerializer
    from posthog.api.user import UserSerializer

    from products.access_control.backend.facade.user_access_control import UserAccessControl

    user = cast("User", request.user)
    full_stage: dict[str, Any] = {
        "current_user": _serialize_app_context_stage(
            UserSerializer(user, context={"request": request}), FULL_STAGE_USER_FIELDS, "full"
        )
    }
    if user.team and UserAccessControl(user=user, team=user.team).has_project_access:
        # The id lets the page skip fields for a team it no longer shows.
        full_stage["current_team"] = {
            "id": user.team.id,
            **_serialize_app_context_stage(
                TeamSerializer(user.team, context={"request": request}), FULL_STAGE_TEAM_FIELDS, "full"
            ),
        }
        full_stage["current_project"] = _serialize_app_context_stage(
            ProjectSerializer(user.team.project, context={"request": request}), FULL_STAGE_PROJECT_FIELDS, "full"
        )
        full_stage["has_person_email"] = get_has_person_email(user.team)
    return full_stage


def render_template(
    template_name: str,
    request: HttpRequest,
    context: Optional[dict] = None,
    *,
    team_for_public_context: Optional["Team"] = None,
    status_code: Optional[int] = None,
) -> HttpResponse:
    """Render Django template.

    If team_for_public_context is provided, this means this is a public page such as a shared dashboard.
    """

    context = get_context_for_template(template_name, request, context, team_for_public_context)
    template = get_template(template_name)

    html = template.render(context, request=request)
    response = HttpResponse(html)
    if status_code:
        response.status_code = status_code
    if not request.user.is_anonymous:
        patch_cache_control(response, no_store=True)

    return response


def resolve_self_capture_team() -> Optional["Team"]:
    """Resolve the team a local/self-hosted instance should treat as its own.

    Mirrors the self-capture chain: the most-recently-active user's current team,
    then the first team on the instance, then None. Safe before migrations have run
    and when no users/teams exist. Loads a full Team row (no `.only(...)`) so callers
    can read any field without a deferred-field lazy query on a background thread.
    """
    User = apps.get_model("posthog", "User")
    Team = apps.get_model("posthog", "Team")
    try:
        user = (
            User.objects.filter(last_login__isnull=False).order_by("-last_login").select_related("current_team").first()
        )
        if user and getattr(user, "current_team", None):
            return user.current_team
        return Team.objects.first()
    except ProgrammingError:
        # Tables absent before migrations have run; `.first()` returns None otherwise.
        return None


def get_self_capture_team_id() -> Optional[int]:
    """team_id form of `resolve_self_capture_team()` — the team self-capture events route to.

    For the team whose flag definitions represent this instance, use `get_dogfood_flags_team_id`.
    """
    team = resolve_self_capture_team()
    return team.id if team is not None else None


def resolve_dogfood_flags_team() -> Optional["Team"]:
    """Resolve the team whose flag DEFINITIONS represent this instance's own flags.

    For internal feature_enabled() dogfooding on local/self-hosted. This is the same
    team `sync_feature_flags_from_api` writes imported flags to: `project.teams.first()`
    — the first/oldest team by PK. Deliberately NOT current_team-based (that is
    `resolve_self_capture_team`, which routes analytics events and can point at a team
    holding no flag definitions). Safe before migrations have run / when no teams exist.
    """
    Team = apps.get_model("posthog", "Team")
    try:
        # Order by PK to match the sync write target (`project.teams.first()`).
        return Team.objects.order_by("pk").first()
    except ProgrammingError:
        # Table absent before migrations have run.
        return None


def get_dogfood_flags_team_id() -> Optional[int]:
    """team_id form of `resolve_dogfood_flags_team()`, for the flag-cache provider."""
    team = resolve_dogfood_flags_team()
    return team.id if team is not None else None


def get_explicit_self_team_id() -> Optional[int]:
    """The `POSTHOG_SELF_TEAM_ID` operator override, or None when it is unset.

    Truthiness, not `is not None`: an empty env var means "unset" and must fall through to the
    defaults, not crash on int("").
    """
    raw_team_id = os.environ.get("POSTHOG_SELF_TEAM_ID")
    return int(raw_team_id) if raw_team_id else None


def resolve_self_flags_team() -> Optional["Team"]:
    """Resolve the team whose flag definitions represent this instance, honoring the override.

    This must stay in lockstep with `_build_flag_provider()`, which pins the same team for the
    server-side bootstrap. posthog-js evaluates PostHog's own gating flags with this team's token,
    so when the two resolve to different teams the browser reloads flags against a team that holds
    no definitions for them.

    When the override names a team that does not exist, return None rather than another team: the
    provider still pins definitions to that id, so substituting a different team here reintroduces
    the mismatch above.
    """
    Team = apps.get_model("posthog", "Team")
    explicit_team_id = get_explicit_self_team_id()
    if explicit_team_id is None:
        return resolve_dogfood_flags_team()
    try:
        return Team.objects.filter(pk=explicit_team_id).first()
    except ProgrammingError:
        # Table absent before migrations have run.
        return None


def _build_flag_provider() -> "HyperCacheFlagProvider":
    """Construct the HyperCache flag-definition provider for this deploy.

    Single source of truth shared by PostHogConfig.ready() (WSGI) and
    initialize_self_capture_api_token() (ASGI). Callers assign the result to
    posthoganalytics.flag_definition_cache_provider and handle loading themselves.
    """
    from products.feature_flags.backend.cache_keys import (
        EU_CROSS_REGION_MIRROR_CACHE_KEY,  # noqa: PLC0415 — this core module doesn't otherwise depend on product code
    )
    from products.feature_flags.backend.sdk_cache_provider import (  # noqa: PLC0415 — keeps the heavy dep off the import path
        HyperCacheFlagProvider,
    )

    explicit_team_id = get_explicit_self_team_id()
    if explicit_team_id is not None:
        # Operator override: pin the flag-definitions team explicitly. The browser token resolves
        # through the same override in resolve_self_flags_team(), so both stay on this team.
        return HyperCacheFlagProvider.for_static_team(explicit_team_id)
    if settings.SELF_CAPTURE and not settings.E2E_TESTING:
        # Local/self-hosted: read flag definitions from the dogfood team
        # (project.teams.first()), resolved lazily once teams/migrations exist.
        # Intentionally the FIRST team, not self-capture's current_team — see
        # resolve_dogfood_flags_team().
        return HyperCacheFlagProvider.for_dynamic_resolution(get_dogfood_flags_team_id)
    if get_instance_region() == "EU":
        # EU has no rows for PostHog's own team — reads go to the sentinel-keyed
        # mirror that cross_region_flag_sync writes (see the key's definition).
        return HyperCacheFlagProvider.for_static_team(EU_CROSS_REGION_MIRROR_CACHE_KEY)
    # Cloud (SELF_CAPTURE off) or E2E, non-EU: the canonical PostHog-internal team is 2.
    return HyperCacheFlagProvider.for_static_team(2)


async def initialize_self_capture_api_token():
    """Configure `posthoganalytics` for self-capture, ASGI-compatible (async).

    Overwrites process-global SDK config (api_key, host, disabled, and the
    flag-definition cache provider) from the DB-resolved self-capture team — the
    async counterpart to PostHogConfig.ready()'s WSGI path. Mainly the local dev
    self-capture bootstrap; also invoked by the Dagster PostHogAnalyticsResource.
    """
    team = await sync_to_async(resolve_self_capture_team)()
    local_api_key = team.api_token if team else None

    # This is running _after_ PostHogConfig.ready(), so we re-enable posthoganalytics while setting the params
    if local_api_key is not None:
        posthoganalytics.disabled = False
        posthoganalytics.api_key = local_api_key
        posthoganalytics.host = settings.SELF_CAPTURE_HOST or settings.SITE_URL

        # ready() wires the flag-definition provider only when posthoganalytics is enabled at
        # that point — true for WSGI but NOT for ASGI, where self-capture is deferred to here.
        # Without this the ASGI process has no local flag definitions and falls back to a remote
        # flags call against SITE_URL (unreachable server-side in dev), so feature_enabled()
        # always returns False. Mirror ready() so ASGI evaluates flags from HyperCache too.
        posthoganalytics.flag_definition_cache_provider = _build_flag_provider()  # ty: ignore[invalid-assignment]

        if posthoganalytics.feature_flag_definitions() is None:
            await sync_to_async(posthoganalytics.load_feature_flags)()


BOTH_DEFAULTS_PRESENT_TTL_SECONDS = 24 * 60 * 60
ONE_DEFAULT_PRESENT_TTL_SECONDS = 30 * 60


def _default_event_info_cache_key(team_id: int) -> str:
    return f"default_event_info:{team_id}"


@tracer.start_as_current_span("template.default_event_info")
def get_default_event_info(team: "Team") -> dict:
    from products.event_definitions.backend.models import EventDefinition

    cache_key = _default_event_info_cache_key(team.id)
    cached = get_safe_cache(cache_key)
    if cached is not None:
        return cached

    existing_names = set(
        EventDefinition.objects.filter(team=team, name__in=["$pageview", "$screen"]).values_list("name", flat=True)
    )
    has_pageview = "$pageview" in existing_names
    has_screen = "$screen" in existing_names

    if has_pageview:
        default_event_name = "$pageview"
    elif has_screen:
        default_event_name = "$screen"
    elif EventDefinition.objects.filter(team=team).exists():
        default_event_name = None
    else:
        default_event_name = "$pageview"

    result = {
        "default_event_name": default_event_name,
        "has_pageview": has_pageview,
        "has_screen": has_screen,
    }

    # Only cache positive answers: a negative result might just mean events haven't
    # been ingested yet. With both true the answer is fully monotonic so we can
    # cache for a day; with only one true the team might still be setting up the
    # other surface (e.g. wired up web, later wires up mobile) so cap the TTL.
    ttl = _default_event_info_ttl(has_pageview=has_pageview, has_screen=has_screen)
    if ttl is not None:
        safe_cache_set(cache_key, result, timeout=ttl)

    return result


def _default_event_info_ttl(*, has_pageview: bool, has_screen: bool) -> int | None:
    if has_pageview and has_screen:
        return BOTH_DEFAULTS_PRESENT_TTL_SECONDS
    if has_pageview or has_screen:
        return ONE_DEFAULT_PRESENT_TTL_SECONDS
    return None


def invalidate_default_event_info_cache(team_id: int) -> None:
    safe_cache_delete(_default_event_info_cache_key(team_id))


def get_default_event_name(team: "Team") -> str | None:
    return get_default_event_info(team)["default_event_name"]


HAS_PERSON_EMAIL_PRESENT_TTL_SECONDS = 24 * 60 * 60
HAS_PERSON_EMAIL_ABSENT_TTL_SECONDS = 30 * 60
HAS_PERSON_EMAIL_ABSENT_YOUNG_PROJECT_TTL_SECONDS = 60
YOUNG_PROJECT_AGE = datetime.timedelta(days=7)


def _has_person_email_cache_key(project_id: int) -> str:
    return f"has_person_email:project:{project_id}"


def _has_person_email_ttl(team: "Team", has_person_email: bool) -> int:
    if has_person_email:
        return HAS_PERSON_EMAIL_PRESENT_TTL_SECONDS
    # Most writes bypass the invalidation signal (raw-SQL ingestion via
    # property-defs-rs, bulk_create/queryset.update, renames, the EE subclass), so
    # these TTLs are the real freshness bound — for a project still setting up, the
    # only thing standing between "started sending email" and the flag flipping.
    if timezone.now() - team.project.created_at < YOUNG_PROJECT_AGE:
        return HAS_PERSON_EMAIL_ABSENT_YOUNG_PROJECT_TTL_SECONDS
    return HAS_PERSON_EMAIL_ABSENT_TTL_SECONDS


@tracer.start_as_current_span("template.has_person_email")
def get_has_person_email(team: "Team") -> bool:
    from products.event_definitions.backend.models import PropertyDefinition
    from products.event_definitions.backend.models.property_definition import PERSON_EMAIL_PROPERTY_NAME

    cache_key = _has_person_email_cache_key(team.project_id)
    cached = get_safe_cache(cache_key)
    if cached is not None:
        return cached

    has_person_email = (
        PropertyDefinition.objects.alias(
            effective_project_id=Coalesce("project_id", "team_id", output_field=models.BigIntegerField())
        )
        .filter(
            effective_project_id=team.project_id, type=PropertyDefinition.Type.PERSON, name=PERSON_EMAIL_PROPERTY_NAME
        )
        .exists()
    )

    safe_cache_set(cache_key, has_person_email, timeout=_has_person_email_ttl(team, has_person_email))

    return has_person_email


def invalidate_has_person_email_cache(project_id: int) -> None:
    safe_cache_delete(_has_person_email_cache_key(project_id))


def friendly_time(seconds: float):
    minutes, seconds = divmod(seconds, 60.0)
    hours, minutes = divmod(minutes, 60.0)
    return "{hours}{minutes}{seconds}".format(
        hours=f"{int(hours)} hours " if hours > 0 else "",
        minutes=f"{int(minutes)} minutes " if minutes > 0 else "",
        seconds=f"{int(seconds)} seconds" if seconds > 0 or (minutes == 0 and hours == 0) else "",
    ).strip()


def _is_valid_ip_address(ip: str) -> bool:
    """Validate that a string is a properly formatted IP address."""
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def get_ip_address(request: HttpRequest) -> str:
    """use requestobject to fetch client machine's IP Address"""
    x_forwarded_for = request.headers.get("x-forwarded-for")
    ip: str | None
    if x_forwarded_for:
        ip = x_forwarded_for.split(",")[0].strip()
    else:
        ip = request.META.get("REMOTE_ADDR")

    if not ip:
        return ""

    # Strip port from ip address as Azure gateway handles x-forwarded-for incorrectly
    # IPv6 with port: [2001:db8::1]:8080 -> 2001:db8::1
    # IPv4 with port: 192.168.1.1:8080 -> 192.168.1.1
    if ip.startswith("["):
        # IPv6 with brackets, possibly with port
        bracket_end = ip.find("]")
        if bracket_end != -1:
            ip = ip[1:bracket_end]
    elif ip.count(":") == 1:
        # IPv4 with port (single colon)
        ip = ip.split(":")[0]

    # Validate IP format to prevent malformed input from reaching downstream code
    if not _is_valid_ip_address(ip):
        return ""

    return ip


def sanitize_ip_address(ip: Any) -> Optional[str]:
    """Return the value only if it is a valid IP address string, otherwise None.

    Use this before persisting an externally supplied IP so a malformed or non-string
    value can't reach an IP database column and fail the write.
    """
    if not isinstance(ip, str):
        return None
    return _normalize_ip(ip)


def _normalize_ip(ip: str) -> Optional[str]:
    """Strip an optional port and validate; returns None if the result isn't a valid IP."""
    if ip.startswith("["):
        # IPv6 with brackets, possibly with port: [2001:db8::1]:8080 -> 2001:db8::1
        bracket_end = ip.find("]")
        if bracket_end != -1:
            ip = ip[1:bracket_end]
    elif ip.count(":") == 1:
        # IPv4 with port: 192.168.1.1:8080 -> 192.168.1.1
        ip = ip.split(":")[0]
    return ip if _is_valid_ip_address(ip) else None


def get_trusted_client_ip(request: HttpRequest) -> Optional[str]:
    """Client IP validated against the trusted-proxy chain (settings.TRUSTED_PROXIES / TRUST_ALL_PROXIES).

    Unlike get_ip_address, which trusts the left-most X-Forwarded-For value, this accepts the
    forwarded client IP only when every proxy hop is a trusted proxy — otherwise it returns None.
    Use it for security decisions so a spoofed X-Forwarded-For header can't dictate the result.
    """
    client_ip = request.META.get("REMOTE_ADDR")
    if getattr(settings, "USE_X_FORWARDED_HOST", False):
        forwarded_for = [ip.strip() for ip in (request.headers.get("x-forwarded-for") or "").split(",") if ip.strip()]
        if forwarded_for:
            closest_proxy = client_ip
            client_ip = forwarded_for.pop(0)
            if settings.TRUST_ALL_PROXIES:
                return _normalize_ip(client_ip)
            trusted = [p.strip() for p in (settings.TRUSTED_PROXIES or "").split(",") if p.strip()]
            for proxy in [closest_proxy, *forwarded_for]:
                normalized = _normalize_ip(proxy) if proxy else None
                if normalized is None or normalized not in trusted:
                    return None
    return _normalize_ip(client_ip) if client_ip else None


def get_short_user_agent(request: HttpRequest) -> str:
    """Returns browser and OS info from user agent, eg: 'Chrome 135.0.0 on macOS 10.15'"""
    user_agent_str = request.headers.get("user-agent")
    if not user_agent_str:
        return ""

    # Deferred: posthog.utils is imported all over at django.setup(); user_agents is only needed on
    # this request-time UA-parsing path, so keep it off the startup path.
    from user_agents import parse  # noqa: PLC0415

    user_agent = parse(user_agent_str)

    # strip the last (patch/build) number from the version, it can change frequently
    browser_version = ".".join(str(x) for x in user_agent.browser.version[:3])
    os_version = ".".join(str(x) for x in user_agent.os.version[:2])

    # this value is not directly returned by an http route
    # nosemgrep: python.flask.security.audit.directly-returned-format-string.directly-returned-format-string
    return f"{user_agent.browser.family} {browser_version} on {user_agent.os.family} {os_version}"


def dict_from_cursor_fetchall(cursor):
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def convert_property_value(input: Union[str, bool, dict, list, int, Optional[str]]) -> str:
    if isinstance(input, bool):
        if input is True:
            return "true"
        return "false"
    if isinstance(input, dict) or isinstance(input, list):
        return json.dumps(input, sort_keys=True)
    return str(input)


def get_compare_period_dates(
    date_from: datetime.datetime,
    date_to: datetime.datetime,
    date_from_delta_mapping: Optional[dict[str, int]],
    date_to_delta_mapping: Optional[dict[str, int]],
    interval: str,
    exclude_incomplete_periods: bool = False,
) -> tuple[datetime.datetime, datetime.datetime]:
    diff = date_to - date_from
    new_date_from = date_from - diff
    new_date_to = date_from
    if interval == "hour":
        # Align previous period time range with that of the current period, so that results are comparable day-by-day
        # (since variations based on time of day are major)
        new_date_from = new_date_from.replace(
            hour=date_from.hour, minute=date_from.minute, second=date_from.second, microsecond=date_from.microsecond
        )
        new_date_to = (new_date_from + diff).replace(
            minute=date_to.minute, second=date_to.second, microsecond=date_to.microsecond
        )
    elif interval != "minute":
        # Align previous period time range to same boundaries as current period
        new_date_from = new_date_from.replace(
            hour=date_from.hour, minute=date_from.minute, second=date_from.second, microsecond=date_from.microsecond
        )
        # Handle date_from = -7d, -14d etc. specially
        if (
            interval == "day"
            and date_from_delta_mapping
            and date_from_delta_mapping.get("days", None)
            and date_from_delta_mapping["days"] % 7 == 0
            and not date_to_delta_mapping
            # With excludeIncompletePeriods the ongoing day is clipped out of the range, so -7d
            # covers exactly 7 complete days and the extra day would misalign the previous period.
            and not exclude_incomplete_periods
        ):
            # KLUDGE: Unfortunately common relative date ranges such as "Last 7 days" (-7d) or "Last 14 days" (-14d)
            # are wrong because they treat the current ongoing day as an _extra_ one. This means that those ranges
            # are in reality, respectively, 8 and 15 days long. So for the common use case of comparing weeks,
            # it's not possible to just use that period length directly - the results for the previous period
            # would be misaligned by a day.
            # The proper fix would be making -7d actually 7 days, but that requires careful consideration.
            # As a quick fix for the most common week-by-week case, we just always add a day to counteract the woes
            # of relative date ranges:
            new_date_from += datetime.timedelta(days=1)
        new_date_to = (new_date_from + diff).replace(
            hour=date_to.hour, minute=date_to.minute, second=date_to.second, microsecond=date_to.microsecond
        )
    return new_date_from, new_date_to


def generate_cache_key_prefix(team_pk: int) -> str:
    """The query cache is a single keyspace shared by every team, so each key carries its own team."""
    return f"cache_{team_pk}_"


def generate_cache_key(team_pk: int, stringified: str) -> str:
    return f"{generate_cache_key_prefix(team_pk)}{hashlib.sha256(stringified.encode('utf-8')).hexdigest()}"


def get_celery_heartbeat() -> Union[str, int]:
    last_heartbeat = get_client().get("POSTHOG_HEARTBEAT")
    worker_heartbeat = int(time.time()) - int(last_heartbeat) if last_heartbeat else -1

    if 0 <= worker_heartbeat < 300:
        return worker_heartbeat
    return "offline"


def base64_decode(data):
    """
    Decodes base64 bytes into string taking into account necessary transformations to match client libraries.
    """
    if isinstance(data, str):
        data = data.encode("ascii")

    # Check if the data is URL-encoded
    if data.startswith(b"data="):
        data = unquote(data.decode("ascii")).split("=", 1)[1]
        data = data.encode("ascii")
    else:
        # If it's not starting with 'data=', it might be just URL-encoded,
        data = unquote(data.decode("ascii")).encode("ascii")

    # Remove any whitespace and add padding if necessary
    data = data.replace(b" ", b"")
    missing_padding = len(data) % 4
    if missing_padding:
        data += b"=" * (4 - missing_padding)

    decoded = base64.b64decode(data)
    return decoded.decode("utf-8", "surrogatepass")


def decompress(data: Any, compression: str):
    if not data:
        return None

    if compression in ("gzip", "gzip-js"):
        if data == b"undefined":
            raise RequestParsingError(
                "data being loaded from the request body for decompression is the literal string 'undefined'"
            )

        try:
            data = gzip.decompress(data)
        except (EOFError, OSError, zlib.error) as error:
            raise RequestParsingError("Failed to decompress data. {}".format(str(error)))

    if compression == "lz64":
        KLUDGES_COUNTER.labels(kludge="lz64_compression").inc()
        if not isinstance(data, str):
            data = data.decode()
        data = data.replace(" ", "+")

        data = lzstring.LZString().decompressFromBase64(data)

        if not data:
            raise RequestParsingError("Failed to decompress data.")

        data = data.encode("utf-16", "surrogatepass").decode("utf-16")

    # Attempt base64 decoding after decompression
    try:
        base64_decoded = base64_decode(data)
        KLUDGES_COUNTER.labels(kludge=f"base64_after_decompression_{compression}").inc()
        data = base64_decoded
    except Exception:
        pass

    try:
        # Use custom parse_constant to handle NaN, Infinity, etc.
        data = json.loads(data, parse_constant=lambda x: None)
    except (json.JSONDecodeError, UnicodeDecodeError) as error_main:
        if compression == "":
            try:
                # Attempt gzip decompression as fallback for unspecified compression
                fallback = decompress(data, "gzip")
                KLUDGES_COUNTER.labels(kludge="unspecified_gzip_fallback").inc()
                return fallback
            except Exception:
                # Increment a separate counter for JSON parsing failures after all decompression attempts
                # We do this because we're no longer tracking these fallbacks in error tracking (since they're not actionable defects),
                # but we still want to know how often they occur.
                KLUDGES_COUNTER.labels(kludge="json_parse_failure_after_unspecified_gzip_fallback").inc()
                raise UnspecifiedCompressionFallbackParsingError(f"Invalid JSON: {error_main}")
        else:
            raise RequestParsingError(f"Invalid JSON: {error_main}")

    # TODO: data can also be an array, function assumes it's either None or a dictionary.
    return data


# Used by non-DRF endpoints from capture.py and decide.py (/decide, /batch, /capture, etc)
def load_data_from_request(request):
    if request.method == "POST":
        if request.content_type in ["", "text/plain", "application/json"]:
            data = request.body
        else:
            data = request.POST.get("data")
    else:
        data = request.GET.get("data")
        if data:
            KLUDGES_COUNTER.labels(kludge="data_in_get_param").inc()

    # add the data in the scope in case there's an exception
    with posthoganalytics.new_context():
        if isinstance(data, dict):
            posthoganalytics.tag("data", data)
        posthoganalytics.tag(
            "origin",
            request.headers.get("origin", request.headers.get("remote_host", "unknown")),
        )
        posthoganalytics.tag("referer", request.headers.get("referer", "unknown"))
        # since version 1.20.0 posthog-js adds its version to the `ver` query parameter as a debug signal here
        posthoganalytics.tag("library.version", request.GET.get("ver", "unknown"))

        compression = (
            request.GET.get("compression")
            or request.POST.get("compression")
            or request.headers.get("content-encoding", "")
        ).lower()

        return decompress(data, compression)


class SingletonDecorator:
    def __init__(self, klass):
        self.klass = klass
        self.instance = None

    def __call__(self, *args, **kwds):
        if self.instance is None:
            self.instance = self.klass(*args, **kwds)
        return self.instance


def get_machine_id() -> str:
    """A MAC address-dependent ID. Useful for PostHog instance analytics."""
    # MAC addresses are 6 bits long, so overflow shouldn't happen
    # hashing here as we don't care about the actual address, just it being rather consistent
    # nosemgrep: python.lang.security.insecure-hash-algorithms-md5.insecure-hash-algorithm-md5
    return hashlib.md5(uuid.getnode().to_bytes(6, "little")).hexdigest()


def get_table_size(table_name) -> str:
    from django.db import connection

    query = (
        f'SELECT pg_size_pretty(pg_total_relation_size(relid)) AS "size" '
        f"FROM pg_catalog.pg_statio_user_tables "
        f"WHERE relname = '{table_name}'"
    )
    cursor = connection.cursor()
    cursor.execute(query)
    return dict_from_cursor_fetchall(cursor)[0]["size"]


def get_table_approx_count(table_name) -> str:
    from django.db import connection

    query = f"SELECT reltuples::BIGINT as \"approx_count\" FROM pg_class WHERE relname = '{table_name}'"
    cursor = connection.cursor()
    cursor.execute(query)
    return compact_number(dict_from_cursor_fetchall(cursor)[0]["approx_count"])


def compact_number(value: Union[int, float]) -> str:
    """Return a number in a compact format, with a SI suffix if applicable.
    Client-side equivalent: utils.tsx#compactNumber.
    """
    value = float(f"{value:.3g}")
    magnitude = 0
    while abs(value) >= 1000:
        magnitude += 1
        value /= 1000.0
    return f"{value:f}".rstrip("0").rstrip(".") + ["", "K", "M", "B", "T", "P", "E", "Z", "Y"][magnitude]


def is_postgres_alive() -> bool:
    from posthog.models import User

    try:
        User.objects.count()
        return True
    except DatabaseError:
        return False


def is_redis_alive() -> bool:
    try:
        get_redis_info()
        return True
    except BaseException:
        return False


def is_celery_alive() -> bool:
    try:
        return get_celery_heartbeat() != "offline"
    except BaseException:
        return False


def is_plugin_server_alive() -> bool:
    try:
        from posthog.plugins.plugin_server_api import get_plugin_server_status

        plugin_server_status = get_plugin_server_status()
        return plugin_server_status.status_code == 200
    except BaseException:
        return False


def get_plugin_server_job_queues() -> Optional[list[str]]:
    cache_key_value = get_client().get("@posthog-plugin-server/enabled-job-queues")
    if cache_key_value:
        qs = cache_key_value.decode("utf-8").replace('"', "")
        return qs.split(",")
    return None


def is_object_storage_available() -> bool:
    from posthog.storage import object_storage

    try:
        if settings.OBJECT_STORAGE_ENABLED:
            return object_storage.health_check()
        else:
            return False
    except BaseException:
        return False


def get_redis_info() -> Mapping[str, Any]:
    return get_client().info()


def get_redis_queue_depth() -> int:
    return get_celery_broker_client().llen("celery")


def get_instance_realm() -> str:
    """
    Returns the realm for the current instance. `cloud` or 'demo' or `hosted-clickhouse`.

    Historically this would also have returned `hosted` for hosted postgresql based installations
    """
    if is_cloud():
        return "cloud"
    elif settings.DEMO:
        return "demo"
    else:
        return "hosted-clickhouse"


def get_instance_region() -> Optional[str]:
    """
    Returns the region for the current Cloud instance. `US`, `EU` or `DEV`.
    """
    return settings.CLOUD_DEPLOYMENT


def get_can_create_org(user: Union["AbstractBaseUser", "AnonymousUser"]) -> bool:
    """Returns whether a new organization can be created in the current instance.

    Organizations can be created only in the following cases:
    - if on PostHog Cloud
    - if running end-to-end tests
    - if there's no organization yet
    - if DEBUG is True
    - if an appropriate license is active and MULTI_ORG_ENABLED is True
    """
    from posthog.models.organization import Organization

    if (
        is_cloud()  # There's no limit of organizations on Cloud
        or (settings.DEMO and user.is_anonymous)  # Demo users can have a single demo org, but not more
        or settings.E2E_TESTING
        or settings.DEBUG
        or not Organization.objects.filter(for_internal_metrics=False).exists()  # Definitely can create an org if zero
    ):
        return True

    if settings.MULTI_ORG_ENABLED:
        license = get_cached_instance_license()
        if license is not None and AvailableFeature.ZAPIER in license.available_features:
            return True
        else:
            logger.warning("You have configured MULTI_ORG_ENABLED, but not the required premium PostHog plan!")

    return False


def get_instance_available_sso_providers() -> dict[str, bool]:
    """
    Returns a dictionary containing final determination to which SSO providers are available.
    SAML is not included in this method as it can only be configured domain-based and not instance-based (see `OrganizationDomain` for details)
    Validates configuration settings and license validity (if applicable).
    """
    output: dict[str, bool] = {
        "github": bool(settings.SOCIAL_AUTH_GITHUB_KEY and settings.SOCIAL_AUTH_GITHUB_SECRET),
        "gitlab": bool(settings.SOCIAL_AUTH_GITLAB_KEY and settings.SOCIAL_AUTH_GITLAB_SECRET),
        "google-oauth2": False,
        # Demo social signups get is_staff, and ChatGPT has no trusted-domain restriction like Google has there
        "chatgpt": not settings.DEMO and bool(settings.SOCIAL_AUTH_CHATGPT_KEY and settings.SOCIAL_AUTH_CHATGPT_SECRET),
    }

    # Get license information
    bypass_license: bool = is_cloud() or settings.DEMO
    license = None
    if not bypass_license:
        try:
            from ee.models.license import License
        except ImportError:
            pass
        else:
            license = License.objects.first_valid()

    if getattr(settings, "SOCIAL_AUTH_GOOGLE_OAUTH2_KEY", None) and getattr(
        settings,
        "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET",
        None,
    ):
        if bypass_license or (license is not None and AvailableFeature.SOCIAL_SSO in license.available_features):
            output["google-oauth2"] = True
        else:
            logger.warning("You have Google login set up, but not the required license!")

    return output


def flatten(i: Union[list, tuple], max_depth=10) -> Generator:
    for el in i:
        if isinstance(el, list) and max_depth > 0:
            yield from flatten(el, max_depth=max_depth - 1)
        else:
            yield el


def get_daterange(
    start_date: Optional[datetime.datetime],
    end_date: Optional[datetime.datetime],
    frequency: str,
) -> list[Any]:
    """
    Returns list of a fixed frequency Datetime objects between given bounds.

    Parameters:
        start_date: Left bound for generating dates.
        end_date: Right bound for generating dates.
        frequency: Possible options => minute, hour, day, week, month
    """

    delta = DATERANGE_MAP[frequency]

    if not start_date or not end_date:
        return []

    time_range = []
    if frequency != "minute" and frequency != "hour":
        start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        end_date = end_date.replace(hour=0, minute=0, second=0, microsecond=0)
    if frequency == "week":
        start_date -= datetime.timedelta(days=(start_date.weekday() + 1) % 7)
    if frequency != "month":
        while start_date <= end_date:
            time_range.append(start_date)
            start_date += delta
    else:
        if start_date.day != 1:
            start_date = (start_date.replace(day=1)).replace(day=1)
        while start_date <= end_date:
            time_range.append(start_date)
            start_date = (start_date.replace(day=1) + delta).replace(day=1)
    return time_range


def get_safe_cache(cache_key: str) -> Any:
    try:
        cached_result = cache.get(cache_key)  # cache.get is safe in most cases
        return cached_result
    except Exception:  # if it errors out, the cache is probably corrupted
        try:
            cache.delete(cache_key)  # in that case, try to delete the cache
        except Exception:
            pass
    return None


def ensure_utc(value: dt.datetime) -> dt.datetime:
    """Treat a tz-naive datetime as UTC, so it can be compared against tz-aware values.

    ClickHouse and some third-party APIs hand back naive datetimes that are UTC by contract.
    """
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def safe_cache_set(cache_key: str, value: Any, timeout: int | None = None) -> None:
    """Best-effort cache write. Logs a warning on failure so Redis blips
    are visible during incidents without breaking the calling request."""
    try:
        cache.set(cache_key, value, timeout)
    except Exception:
        logger.warning("safe_cache_set_failure", cache_key=cache_key, exc_info=True)


def safe_cache_add(cache_key: str, value: Any, timeout: int | None = None) -> bool:
    """Best-effort atomic set-if-absent. Returns True if this caller set the key
    (i.e. won the race), False if it was already present — useful for cross-process
    throttles where a wave of workers must act at most once per window.

    On a cache failure, returns True so the caller still proceeds (e.g. captures the
    error) rather than silently dropping the signal, matching the fail-visible
    behaviour of the other safe_cache_* helpers."""
    try:
        return bool(cache.add(cache_key, value, timeout))
    except Exception:
        logger.warning("safe_cache_add_failure", cache_key=cache_key, exc_info=True)
        return True


def safe_cache_delete(cache_key: str) -> None:
    """Best-effort cache delete. Logs a warning on failure so Redis blips
    are visible during incidents without breaking the calling request."""
    try:
        cache.delete(cache_key)
    except Exception:
        logger.warning("safe_cache_delete_failure", cache_key=cache_key, exc_info=True)


def capture_exception_throttled(throttle_key: str, exc: BaseException, ttl: int) -> bool:
    """Capture an exception at most once per ``ttl`` window across processes (gated on
    an atomic set-if-absent in the cache). Returns True if this caller captured, False
    if it was throttled, so the caller can record which happened.

    The atomic add means a wave of workers failing at once captures only once, instead
    of each racing past a non-atomic get-then-set."""
    captured = safe_cache_add(throttle_key, True, ttl)
    if captured:
        capture_exception(exc)
    return captured


def is_anonymous_id(distinct_id: str) -> bool:
    # Our anonymous ids are _not_ uuids, but a random collection of strings
    return bool(re.match(ANONYMOUS_REGEX, distinct_id))


def is_valid_regex(value: Any) -> bool:
    try:
        re.compile(value)
        return True
    except re.error:
        return False


def get_absolute_path(to: str) -> str:
    """
    Returns an absolute path in the FS based on posthog/posthog (back-end root folder)
    """
    return os.path.join(__location__, to)


class GenericEmails:
    """
    List of generic emails that we don't want to use to filter out test accounts.
    """

    def __init__(self):
        with open(get_absolute_path("helpers/generic_emails.txt"), encoding="utf-8") as f:
            self.emails = {x.rstrip(): True for x in f}

    def is_generic(self, email: str) -> bool:
        _, separator, domain = email.rpartition("@")
        if not separator:
            return False
        return self.is_generic_domain(domain)

    def is_generic_domain(self, domain: str) -> bool:
        return self.emails.get(domain, False)


# maxsize=2 keeps the previous hour's bucket warm so requests interleaved across the
# top-of-hour boundary don't both pay the ~600-entry pytz walk.
@lru_cache(maxsize=2)
def _timezone_offsets_for_hour(year: int, month: int, day: int, hour: int) -> dict[str, float]:
    now = dt.datetime(year, month, day, hour)
    result = {}
    for tz in pytz.common_timezones:
        try:
            offset = pytz.timezone(tz).utcoffset(now)
        except Exception:
            offset = pytz.timezone(tz).utcoffset(now + dt.timedelta(hours=2))
        offset_hours = int(offset.total_seconds()) / 3600
        result[tz] = offset_hours
    return result


def get_available_timezones_with_offsets() -> dict[str, float]:
    # Bucket by hour so the ~600-pytz-timezone walk only runs at most once per hour
    # per process. Hourly granularity is enough to catch DST transitions promptly.
    now = dt.datetime.now()
    return _timezone_offsets_for_hour(now.year, now.month, now.day, now.hour)


def refresh_requested_by_client(request: Request) -> bool | str:
    return _request_has_key_set(
        "refresh",
        request,
        allowed_values=[
            "async",
            "async_except_on_cache_miss",
            "blocking",
            "force_async",
            "force_blocking",
            "force_cache",
            "lazy_async",
        ],
    )


def cache_requested_by_client(request: Request) -> bool | str:
    return _request_has_key_set("use_cache", request)


def _with_saved_metric_variables(request_filters: dict, dashboard_filters: dict) -> dict:
    """A metric variable that the client sends as its name and selection gets its saved definition."""
    requested = request_filters.get("metricVariables")
    if not isinstance(requested, list):
        return request_filters
    saved = {
        variable["name"]: variable
        for variable in dashboard_filters.get("metricVariables") or []
        if isinstance(variable, dict) and isinstance(variable.get("name"), str)
    }
    metric_variables = []
    for variable in requested:
        if not isinstance(variable, dict) or variable.get("source"):
            metric_variables.append(variable)
            continue
        if not isinstance(variable.get("name"), str):
            raise serializers.ValidationError({"filters_override": "A metric variable name must be a string."})
        if variable["name"] in saved:
            metric_variables.append({**saved[variable["name"]], "current": variable.get("current")})
    return {**request_filters, "metricVariables": metric_variables}


# Breakdown types whose value is parsed as a HogQL expression.
_EXPRESSION_BREAKDOWN_TYPES = frozenset({"hogql", "event_metadata", "data_warehouse", "data_warehouse_person_property"})


def override_carries_hogql(value: Any) -> bool:
    """Whether a client-supplied override holds anything compiled as HogQL, at any depth."""
    from posthog.models.property.property import QUERY_SCOPED_PROPERTY_TYPES

    if isinstance(value, list):
        return any(override_carries_hogql(item) for item in value)
    if not isinstance(value, dict):
        return False
    # A value tagged this way is turned into AST when it fills a placeholder.
    if "__hx_tag" in value or "__hx_ast" in value:
        return True
    kind, breakdown_type = value.get("type"), value.get("breakdown_type")
    # A user-named key such as a variable called `type` can hold a dict, which isn't hashable.
    kind = kind if isinstance(kind, str) else None
    if kind in QUERY_SCOPED_PROPERTY_TYPES or (
        isinstance(breakdown_type, str) and breakdown_type in _EXPRESSION_BREAKDOWN_TYPES
    ):
        return True
    # A client-supplied metric variable definition carries an options query and text spliced into queries.
    if "name" in value and "source" in value:
        return True
    # An item of `breakdowns` names its type in `type`, next to `property`.
    if "property" in value and kind in _EXPRESSION_BREAKDOWN_TYPES:
        return True
    return any(override_carries_hogql(item) for item in value.values())


def require_query_scope_for_hogql_override(request: Request, override: Any, param: str) -> None:
    from posthog.permissions import scopes_caller_lacks

    if not override_carries_hogql(override):
        return
    missing = scopes_caller_lacks(request, ["query:read"])
    if missing:
        from posthog.exceptions import InsufficientScope

        raise InsufficientScope(missing, detail=f"HogQL in {param} also needs: query:read.")


def filters_override_requested_by_client(
    request: Request, dashboard: Optional["AppliedDashboard"], is_shared: bool = False
) -> dict:
    from posthog.auth import SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication

    dashboard_filters = dashboard.filters if dashboard else {}
    raw_override = request.query_params.get("filters_override")

    # Security: never honor client-supplied overrides for shared/embedded access. The
    # successful_authenticator check catches token-authenticated refreshes; is_shared also covers
    # the path-based /shared/<token> page load, where no authenticator runs and the check is blind.
    if (
        not raw_override
        or is_shared
        or isinstance(
            request.successful_authenticator,
            (SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication),
        )
    ):
        return dashboard_filters

    try:
        request_filters = json.loads(raw_override)
    except Exception:
        raise serializers.ValidationError({"filters_override": "Invalid JSON passed in filters_override parameter"})

    # Scan before saved definitions are merged in, so selecting a value on a saved variable stays allowed.
    require_query_scope_for_hogql_override(request, request_filters, "filters_override")
    if isinstance(request_filters, dict):
        request_filters = _with_saved_metric_variables(request_filters, dashboard_filters or {})
    validate_filters_override(request_filters)
    return {**dashboard_filters, **request_filters}


def validate_filters_override(request_filters: Any) -> None:
    from posthog.schema import DashboardFilter

    from posthog.hogql_queries.apply_dashboard_filters import (
        dashboard_filter_from_dict,
        normalize_dashboard_filters_properties,
    )

    if not isinstance(request_filters, dict):
        raise serializers.ValidationError({"filters_override": "filters_override must be a JSON object."})

    try:
        dashboard_filter_from_dict(normalize_dashboard_filters_properties(request_filters))
    except PydanticValidationError as e:
        accepted_keys = ", ".join(DashboardFilter.model_fields)
        unknown_keys = sorted(
            {
                str(error["loc"][0])
                for error in e.errors()
                if error["type"] == "extra_forbidden" and len(error["loc"]) == 1
            }
        )
        if unknown_keys:
            detail = f"Unknown key(s) in filters_override: {', '.join(unknown_keys)}. Accepted keys: {accepted_keys}."
        else:
            first_error = e.errors()[0]
            location = ".".join(str(part) for part in first_error["loc"])
            detail = f"Invalid value in filters_override at '{location}': {first_error['msg']}."
        raise serializers.ValidationError({"filters_override": detail})
    except ValueError as e:
        raise serializers.ValidationError({"filters_override": f"Invalid value in filters_override: {e}."})


def variables_override_requested_by_client(
    request: Optional[Request],
    dashboard: Optional["AppliedDashboard"],
    variables: list["InsightVariableDefinition"],
    is_shared: bool = False,
) -> Optional[dict[str, dict]]:
    from posthog.auth import SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication

    from products.product_analytics.backend.facade.api import map_stale_to_latest

    dashboard_variables = (dashboard and dashboard.variables) or {}
    raw_override = request.query_params.get("variables_override") if request else None

    # Security: never honor client-supplied overrides for shared/embedded access. The
    # successful_authenticator check catches token-authenticated refreshes; is_shared also covers
    # the path-based /shared/<token> page load, where no authenticator runs and the check is blind.
    if (
        not raw_override
        or is_shared
        or (
            request
            and isinstance(
                request.successful_authenticator,
                (SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication),
            )
        )
    ):
        return map_stale_to_latest(dashboard_variables, variables)

    try:
        request_variables = json.loads(raw_override)
    except Exception:
        raise serializers.ValidationError({"variables_override": "Invalid JSON passed in variables_override parameter"})
    if request:
        require_query_scope_for_hogql_override(request, request_variables, "variables_override")

    return map_stale_to_latest({**dashboard_variables, **request_variables}, variables)


def tile_filters_override_requested_by_client(
    request: Request, tile_filters: dict | None, is_shared: bool = False
) -> dict:
    from posthog.auth import SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication

    tile_filters = tile_filters or {}
    raw_override = request.query_params.get("tile_filters_override")

    # Security: never honor client-supplied overrides for shared/embedded access. The
    # successful_authenticator check catches token-authenticated refreshes; is_shared also covers
    # the path-based /shared/<token> page load, where no authenticator runs and the check is blind.
    if (
        not raw_override
        or is_shared
        or isinstance(
            request.successful_authenticator,
            (SharingAccessTokenAuthentication, SharingPasswordProtectedAuthentication),
        )
    ):
        return tile_filters

    try:
        request_filters = json.loads(raw_override)
    except Exception:
        raise serializers.ValidationError(
            {"tile_filters_override": "Invalid JSON passed in tile_filters_override parameter"}
        )
    require_query_scope_for_hogql_override(request, request_filters, "tile_filters_override")

    return {**tile_filters, **request_filters}


def _request_has_key_set(key: str, request: Request, allowed_values: Optional[list[str]] = None) -> bool | str:
    query_param = request.query_params.get(key)
    data_value = request.data.get(key)

    value = query_param if query_param is not None else data_value

    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if str(value).lower() in ["true", "1", "yes", ""]:  # "" means it's set but no value
        return True
    if str(value).lower() in ["false", "0", "no"]:
        return False
    if allowed_values and value in allowed_values:
        assert isinstance(value, str)
        return value
    return False


def str_to_int_set(value: Any) -> set[int]:
    """Return a set of integers"""
    if not value:
        return set[int]([])
    with suppress(Exception):
        as_json = json.loads(str(value))
        return {int(v) for v in as_json}
    return set[int]([])


def str_to_bool(value: Any) -> bool:
    """Return whether the provided string (or any value really) represents true. Otherwise, false.
    Just like plugin server stringToBoolean.
    """
    if not value:
        return False
    return str(value).lower() in ("y", "yes", "t", "true", "on", "1")


def safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Safely convert a value to integer, returning default if conversion fails."""
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def get_helm_info_env() -> dict:
    try:
        return json.loads(os.getenv("HELM_INSTALL_INFO", "{}"))
    except Exception:
        return {}


def format_query_params_absolute_url(
    request: Request,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
    offset_alias: Optional[str] = "offset",
    limit_alias: Optional[str] = "limit",
) -> Optional[str]:
    OFFSET_REGEX = re.compile(rf"([&?]{offset_alias}=)(\d+)")
    LIMIT_REGEX = re.compile(rf"([&?]{limit_alias}=)(\d+)")

    url_to_format = request.build_absolute_uri()

    if not url_to_format:
        return None

    if offset:
        if OFFSET_REGEX.search(url_to_format):
            url_to_format = OFFSET_REGEX.sub(rf"\g<1>{offset}", url_to_format)
        else:
            url_to_format = url_to_format + ("&" if "?" in url_to_format else "?") + f"{offset_alias}={offset}"

    if limit:
        if LIMIT_REGEX.search(url_to_format):
            url_to_format = LIMIT_REGEX.sub(rf"\g<1>{limit}", url_to_format)
        else:
            url_to_format = url_to_format + ("&" if "?" in url_to_format else "?") + f"{limit_alias}={limit}"

    return url_to_format


def get_milliseconds_between_dates(d1: dt.datetime, d2: dt.datetime) -> int:
    return abs(int((d1 - d2).total_seconds() * 1000))


def encode_get_request_params(data: dict[str, Any]) -> dict[str, str]:
    return {
        key: encode_value_as_param(value=value)
        for key, value in data.items()
        # NOTE: we cannot encode `None` as a GET parameter, so we simply omit it
        if value is not None
    }


class DataclassJSONEncoder(json.JSONEncoder):
    def default(self, o):
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            return dataclasses.asdict(o)
        return super().default(o)


def encode_value_as_param(value: Union[str, list, dict, datetime.datetime]) -> str:
    if isinstance(value, list | dict | tuple):
        return json.dumps(value, cls=DataclassJSONEncoder)
    elif isinstance(value, Enum):
        return value.value
    elif isinstance(value, datetime.datetime):
        return value.isoformat()
    else:
        return value


def is_json(val):
    if isinstance(val, int):
        return False

    try:
        int(val)
        return False
    except:
        pass
    try:
        json.loads(val)
    except (ValueError, TypeError):
        return False
    return True


def cast_timestamp_or_now(timestamp: Optional[Union[datetime.datetime, str]]) -> str:
    if not timestamp:
        timestamp = timezone.now()

    # clickhouse specific formatting
    if isinstance(timestamp, str):
        timestamp = parser.isoparse(timestamp)
    else:
        timestamp = timestamp.astimezone(ZoneInfo("UTC"))

    return timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")


def parse_crontab(schedule: str) -> crontab:
    """Parse a five-field cron string. Raises for a wrong field count or an invalid field."""
    minute, hour, day_of_month, month_of_year, day_of_week = schedule.strip().split(" ")
    return crontab(
        minute=minute,
        hour=hour,
        day_of_month=day_of_month,
        month_of_year=month_of_year,
        day_of_week=day_of_week,
    )


def get_crontab(schedule: Optional[str]) -> Optional[crontab]:
    if schedule is None or schedule == "":
        return None

    try:
        return parse_crontab(schedule)
    except Exception as err:
        capture_exception(err)
        return None


def generate_short_id():
    """Generate securely random 8 characters long alphanumeric ID."""
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))


def get_week_start_for_country_code(country_code: str) -> int:
    # Data from https://github.com/unicode-cldr/cldr-core/blob/master/supplemental/weekData.json
    if country_code in [
        "AG",
        "AS",
        "AU",
        "BD",
        "BR",
        "BS",
        "BT",
        "BW",
        "BZ",
        "CA",
        "CN",
        "CO",
        "DM",
        "DO",
        "ET",
        "GT",
        "GU",
        "HK",
        "HN",
        "ID",
        "IL",
        "IN",
        "JM",
        "JP",
        "KE",
        "KH",
        "KR",
        "LA",
        "MH",
        "MM",
        "MO",
        "MT",
        "MX",
        "MZ",
        "NI",
        "NP",
        "PA",
        "PE",
        "PH",
        "PK",
        "PR",
        "PT",
        "PY",
        "SA",
        "SG",
        "SV",
        "TH",
        "TT",
        "TW",
        "UM",
        "US",
        "VE",
        "VI",
        "WS",
        "YE",
        "ZA",
        "ZW",
    ]:
        return 0  # Sunday
    if country_code in [
        "AE",
        "AF",
        "BH",
        "DJ",
        "DZ",
        "EG",
        "IQ",
        "IR",
        "JO",
        "KW",
        "LY",
        "OM",
        "QA",
        "SD",
        "SY",
    ]:
        return 6  # Saturday
    return 1  # Monday


def sleep_time_generator() -> Generator[float]:
    # a generator that yield an exponential back off between 0.1 and 3 seconds
    for _ in range(10):
        yield 0.1  # 1 second in total
    for _ in range(5):
        yield 0.2  # 1 second in total
    for _ in range(5):
        yield 0.4  # 2 seconds in total
    for _ in range(5):
        yield 0.8  # 4 seconds in total
    for _ in range(10):
        yield 1.5  # 15 seconds in total
    while True:
        yield 3.0


@async_to_sync
async def wait_for_parallel_celery_group(task: Any, expires: Optional[datetime.datetime] = None) -> Any:
    """
    Wait for a group of celery tasks to finish, but don't wait longer than max_timeout.
    For parallel tasks, this is the only way to await the entire group.
    """
    default_expires = datetime.timedelta(minutes=5)

    if not expires:
        expires = datetime.datetime.now(tz=datetime.UTC) + default_expires

    sleep_generator = sleep_time_generator()

    while not task.ready():
        if datetime.datetime.now(tz=datetime.UTC) > expires:
            child_states = []
            child: AsyncResult
            children = task.children or []
            for child in children:
                child_states.append(child.state)
                # this child should not be retried...
                if child.state in ["PENDING", "STARTED"]:
                    # terminating here terminates the process not the task
                    # but if the task is in PENDING or STARTED after 10 minutes
                    # we have to assume the celery process isn't processing another task
                    # see: https://docs.celeryq.dev/en/stable/userguide/workers.html#revoke-revoking-tasks
                    # and: https://docs.celeryq.dev/en/latest/reference/celery.result.html
                    # we terminate the process to avoid leaking an instance of Chrome
                    child.revoke(terminate=True)

            logger.error(
                "Timed out waiting for celery task to finish",
                task_id=task.id,
                ready=task.ready(),
                successful=task.successful(),
                failed=task.failed(),
                task_state=task.state,
                child_states=child_states,
                timeout=expires,
            )
            raise TimeoutError("Timed out waiting for celery task to finish")

        await asyncio.sleep(next(sleep_generator))
    return task


def patchable(fn):
    """
    Decorator which allows patching behavior of a function at run-time.
    Supports chaining multiple patches in sequence, where earlier patches
    are applied before later ones.

    Used in benchmarking scripts and tests.
    """

    import posthog

    if not posthog.settings.TEST:
        return fn

    @wraps(fn)
    def inner(*args, **kwargs):
        # Execute patches in sequence: first patch → second patch → ... → original function
        return execute_patch_chain(0, *args, **kwargs)

    # Initialize empty patch list
    inner._patch_list = []  # type: ignore[attr-defined]

    # Function to execute the patch chain starting from a specific index
    def execute_patch_chain(index, *args, **kwargs):
        # If we've gone through all patches, execute the original function
        if index >= len(inner._patch_list):  # type: ignore[attr-defined]
            return fn(*args, **kwargs)

        # Execute the current patch, passing a function that will invoke the next patch
        next_fn = lambda *a, **kw: execute_patch_chain(index + 1, *a, **kw)
        return inner._patch_list[index](next_fn, *args, **kwargs)  # type: ignore[attr-defined]

    inner._execute_patch_chain = execute_patch_chain  # type: ignore[attr-defined]

    def patch(wrapper):
        # Add the wrapper to the end of the patch list
        inner._patch_list.append(wrapper)  # type: ignore[attr-defined]

    def unpatch():
        # Remove the most recent patch if there is one
        if inner._patch_list:  # type: ignore[attr-defined]
            inner._patch_list.pop()  # type: ignore[attr-defined]

    @contextmanager
    def temp_patch(wrapper):
        """
        Context manager for temporary patching. Adds the wrapper to the patch list
        and removes it when the 'with' block exits.
        """
        patch(wrapper)
        try:
            yield
        finally:
            unpatch()

    inner._patch = patch  # type: ignore[attr-defined]
    inner._unpatch = unpatch  # type: ignore[attr-defined]
    inner._temp_patch = temp_patch  # type: ignore[attr-defined]

    return inner


def camel_to_snake_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def multisort(xs: list, specs: tuple[tuple[str, bool], ...]):
    """
    Takes a list and tuples of field and order to sort them on multiple passes. This
    is useful to sort a list by multiple fields where some of them are ordered differently
    than others.

    Example: `multisort(list(student_objects), (('grade', True), ('age', False)))`

    https://docs.python.org/3/howto/sorting.html#sort-stability-and-complex-sorts
    """
    for key, reverse in reversed(specs):
        xs.sort(key=itemgetter(key), reverse=reverse)
    return xs


def get_from_dict_or_attr(obj: Any, key: str):
    if isinstance(obj, dict):
        return obj.get(key, None)
    elif hasattr(obj, key):
        return getattr(obj, key, None)
    else:
        raise AttributeError(f"Object {obj} has no key {key}")


def is_relative_url(url: str | None) -> bool:
    """
    Returns True if `url` is a relative URL (e.g. "/foo/bar" or "/")
    """
    if url is None:
        return False

    parsed = urlparse(url)

    return (
        parsed.scheme == "" and parsed.netloc == "" and parsed.path.startswith("/") and not parsed.path.startswith("//")
    )


def to_json(obj: dict) -> bytes:
    # pydantic doesn't sort keys reliably, so use orjson to serialize to json
    option = orjson.OPT_SORT_KEYS | orjson.OPT_NON_STR_KEYS
    json_string = orjson.dumps(obj, default=JSONEncoder().default, option=option)

    return json_string


def opt_slash_path(route: str, view: Callable, name: Optional[str] = None) -> URLPattern:
    """Catches path with or without trailing slash, taking into account query param and hash."""
    return re_path(rf"^{route}/?(?:[?#].*)?$", view, name=name)


def get_current_user_from_thread() -> Optional["User"]:
    from threading import current_thread

    request = getattr(current_thread(), "request", None)
    if request and hasattr(request, "user"):
        return request.user
    return None
