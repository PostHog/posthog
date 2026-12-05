from urllib.parse import quote
from uuid import uuid4

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

import posthoganalytics

from posthog.event_usage import report_user_action
from posthog.models.user import User
from posthog.utils import get_instance_region

HOG_SETUP_PROMPT = "Set up PostHog with https://posthog.com/install.sh"


def hog_setup_prompt(cloud_deployment: str | None) -> str:
    # hog logs an agent in to US Cloud unless the user asks for the EU, and an EU account would sign up again there.
    if cloud_deployment == "EU":
        return f"{HOG_SETUP_PROMPT}. My PostHog account is on the EU cloud."
    return HOG_SETUP_PROMPT


def claude_code_link(prompt: str) -> str:
    return f"claude://code/new?q={quote(prompt, safe='')}"


def claude_code_web_link(prompt: str) -> str:
    return f"https://claude.ai/code?prompt={quote(prompt, safe='')}"


def _report_setup_event(request: HttpRequest, event: str) -> None:
    if isinstance(request.user, User):
        report_user_action(request.user, event)
    else:
        # Without an explicit id, the SDK's Django middleware takes one from a request header that anyone can set.
        posthoganalytics.capture(distinct_id=str(uuid4()), event=event, properties={"$process_person_profile": False})


@require_GET
def claude_code_setup(request: HttpRequest) -> HttpResponse:
    _report_setup_event(request, "claude code setup opened")
    return render(
        request,
        "claude_code_setup.html",
        {
            "links": {
                "app": claude_code_link(hog_setup_prompt(get_instance_region())),
                "web": reverse("claude_code_setup_web"),
            }
        },
    )


@require_GET
def claude_code_setup_web(request: HttpRequest) -> HttpResponse:
    _report_setup_event(request, "claude code setup fallback used")
    return HttpResponseRedirect(claude_code_web_link(hog_setup_prompt(get_instance_region())))
