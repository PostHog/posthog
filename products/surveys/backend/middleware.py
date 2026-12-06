from collections.abc import Callable

from django.http import HttpRequest, HttpResponse, HttpResponseNotFound
from django.urls import Resolver404, resolve

from products.surveys.backend.api.survey import public_survey_page
from products.surveys.backend.survey_domain import is_posthog_survey_domain, request_domain


class SurveyDomainOnlyServesSurveysMiddleware:
    """Answers 404 on PostHog's survey domain for every route except the hosted survey page.

    Hosted survey pages render content that survey authors write. Keeping login, the API and the
    rest of the app off this host means it never holds a PostHog session cookie for that content to reach.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if is_posthog_survey_domain(request_domain(request)) and not _is_public_survey_page(request.path_info):
            return HttpResponseNotFound()
        return self.get_response(request)


def _is_public_survey_page(path: str) -> bool:
    try:
        return resolve(path).func is public_survey_page
    except Resolver404:
        return False
