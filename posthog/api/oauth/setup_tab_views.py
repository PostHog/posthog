from typing import cast

from django.http import HttpRequest, HttpResponse
from django.utils import timezone

from posthog.models.oauth import OAuthApplication, OAuthGrant, live_oauth_refresh_tokens
from posthog.models.team import Team
from posthog.models.user import User
from posthog.utils import render_template, safe_int


def application_connected_by(user: User, client_id: str) -> OAuthApplication | None:
    application = OAuthApplication.objects.filter(client_id=client_id).first()
    if application is None:
        return None
    # The setup tab opens before the app exchanges its code, so the grant is the only record of the connection until then.
    if (
        OAuthGrant.objects.filter(user=user, application=application, expires__gt=timezone.now()).exists()
        or live_oauth_refresh_tokens(user).filter(application=application).exists()
    ):
        return application
    return None


def project_visible_to(user: User, project_id: int | None) -> Team | None:
    if project_id is None:
        return None
    return user.teams.filter(id=project_id).select_related("organization").first()


def oauth_setup_tab(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    client_id = request.GET.get("client_id")
    # The page names only an app this person connected and a project they can open, so a link cannot make the page
    # vouch for any other app or start setup work in a project the person cannot see.
    application = application_connected_by(user, client_id) if client_id else None
    project = project_visible_to(user, safe_int(request.GET.get("project_id")))
    context: dict[str, object] = {}
    if application:
        context["oauth_setup_tab_application"] = {
            "name": application.name,
            "client_id": application.client_id,
            "logo_uri": application.logo_uri,
        }
    if project:
        context["oauth_setup_tab_project"] = {
            "id": project.id,
            "name": project.name,
            "organization_name": project.organization.name,
        }
    return render_template("index.html", request, context=context)
