"""The view Django renders when the CSRF check refuses a request. It counts the refusal first."""

from django.http import HttpRequest, HttpResponse

import structlog
import posthoganalytics

from posthog.auth import PersonalAPIKeyAuthentication

logger = structlog.get_logger(__name__)

CSRF_FAILURE_METRIC = "auth.csrf.failures"


def _reason_label(reason: str) -> str:
    # Some of Django's reasons embed the request's origin or referer, so the label holds a fixed category instead.
    if reason.startswith("Origin checking failed"):
        return "bad_origin"
    if reason.startswith("Referer checking failed"):
        return "bad_referer"
    if reason == "CSRF cookie not set.":
        return "no_cookie"
    if reason == "CSRF token missing.":
        return "token_missing"
    if reason.startswith("CSRF token"):
        return "bad_token"
    return "other"


def csrf_failure(request: HttpRequest, reason: str = "") -> HttpResponse:
    client = posthoganalytics.default_client
    if client is not None:
        try:
            key_with_source = PersonalAPIKeyAuthentication.find_key_with_source(request)
            client.metrics.count(
                CSRF_FAILURE_METRIC,
                1,
                attributes={
                    "reason": _reason_label(reason),
                    "api_key_source": key_with_source[1] if key_with_source else "none",
                },
            )
        except Exception:
            logger.warning("csrf_failure_metric_failed", exc_info=True)
    # Settings name this module, and contracts modules load settings without Django, so the view import waits until a refusal.
    from django.views.csrf import csrf_failure as django_csrf_failure  # noqa: PLC0415

    return django_csrf_failure(request, reason=reason)
