from django.http import HttpRequest
from django.http.request import split_domain_port

POSTHOG_SURVEY_DOMAIN = "posthogsurveys.com"


def request_domain(request: HttpRequest) -> str:
    # get_host() prefers X-Forwarded-Host, which a client can set. The managed proxy keeps the visitor's Host header.
    domain, _ = split_domain_port(request.META.get("HTTP_HOST", ""))
    return domain


def is_posthog_survey_domain(domain: str) -> bool:
    return domain == POSTHOG_SURVEY_DOMAIN or domain.endswith(f".{POSTHOG_SURVEY_DOMAIN}")
