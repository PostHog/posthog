from django.urls import URLPattern

from posthog.ingress.posthog_docs.provider import build_posthog_docs_provider
from posthog.ingress.views import build_webhook_view
from posthog.utils import opt_slash_path

webhook_urlpatterns: list[URLPattern] = [
    opt_slash_path("docs-reports", build_webhook_view(build_posthog_docs_provider())),
]
