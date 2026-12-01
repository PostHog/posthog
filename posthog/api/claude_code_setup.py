from urllib.parse import quote

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

import posthoganalytics

from posthog.event_usage import report_user_action
from posthog.models.user import User

HOG_INSTALL_COMMAND = "npm install -g hog"
HOG_INSTALL_SCRIPT = "curl -fsSL https://releases.posthog.com/hog/install.sh | sh"

# hog logs an agent in to US Cloud unless the user asks for the EU, and an EU account would sign up again there.
_CLOUD_NAMES = {"US": "US Cloud", "EU": "EU Cloud"}


def hog_setup_prompt(cloud_deployment: str | None) -> str:
    intro = "Set up PostHog in this app with hog, PostHog's command line."
    cloud_name = _CLOUD_NAMES.get(cloud_deployment or "")
    return "\n".join(
        [
            f"{intro} My PostHog account is on {cloud_name}." if cloud_name else intro,
            "",
            f"1. If `hog --version` fails, install hog with `{HOG_INSTALL_COMMAND}`. If npm can't install it, run `{HOG_INSTALL_SCRIPT}` instead.",
            "2. In the app's folder, run `hog setup`, and keep following the steps it returns until it says setup is done.",
        ]
    )


def claude_code_link(prompt: str) -> str:
    return f"claude://code/new?q={quote(prompt, safe='')}"


def claude_web_link(prompt: str) -> str:
    return f"https://claude.ai/new?q={quote(prompt, safe='')}"


def _report_setup_event(request: HttpRequest, event: str) -> None:
    properties = {"region": settings.CLOUD_DEPLOYMENT, "$raw_user_agent": request.headers.get("User-Agent")}
    if isinstance(request.user, User):
        report_user_action(request.user, event, properties)
    else:
        posthoganalytics.capture(distinct_id=None, event=event, properties=properties)


@require_GET
def claude_code_setup(request: HttpRequest) -> HttpResponse:
    _report_setup_event(request, "claude code setup opened")
    return render(
        request,
        "claude_code_setup.html",
        {
            "links": {
                "app": claude_code_link(hog_setup_prompt(settings.CLOUD_DEPLOYMENT)),
                "web": reverse("claude_code_setup_web"),
            }
        },
    )


@require_GET
def claude_code_setup_web(request: HttpRequest) -> HttpResponse:
    _report_setup_event(request, "claude code setup fallback used")
    return HttpResponseRedirect(claude_web_link(hog_setup_prompt(settings.CLOUD_DEPLOYMENT)))
