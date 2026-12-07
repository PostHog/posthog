from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.test.utils import override_settings

from posthog.asgi import PostHogASGIHandler

from products.tasks.backend.presentation.agent_egress_github_ingress import GitHubReadASGI


class _GitHubRequest(ASGIRequest):
    urlconf = "products.tasks.backend.agent_egress_github_urls"


class _GitHubHandler(PostHogASGIHandler):
    request_class = _GitHubRequest

    def load_middleware(self, is_async: bool = False) -> None:
        middleware = [
            path
            for path in settings.MIDDLEWARE
            if path != "products.authorization.backend.middleware.AuthorizationSessionMiddleware"
        ]
        with override_settings(MIDDLEWARE=middleware):
            super().load_middleware(is_async)


application = GitHubReadASGI(_GitHubHandler())
