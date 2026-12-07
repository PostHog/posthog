from typing import Any, ClassVar

from django.http import HttpResponse

from drf_spectacular.utils import extend_schema
from drf_spectacular.views import SCHEMA_KWARGS, SpectacularAPIView
from rest_framework.request import Request
from rest_framework.settings import api_settings

from posthog.rate_limit import OpenApiSchemaThrottle


class CachedSpectacularAPIView(SpectacularAPIView):
    """The served OpenAPI schema, generated once per process and per output format.

    Generation walks every route and serializer, and the result only changes with the code, so a
    process that serves it again from memory returns the same bytes. The schema is generated with
    no request, the same way the `spectacular` command does, so the first caller's user and headers
    cannot leak into what every later caller receives.

    The `lang` and `version` query parameters are ignored. Nothing in the schema is translated and
    the API has no versioning class, so they never changed the content, and keying on free-text
    values would let each new value hold another copy of the schema in memory.
    """

    throttle_classes = [*api_settings.DEFAULT_THROTTLE_CLASSES, OpenApiSchemaThrottle]

    _rendered: ClassVar[dict[str, bytes]] = {}

    @extend_schema(**SCHEMA_KWARGS)
    def get(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        renderer = request.accepted_renderer
        content = self._rendered.get(renderer.media_type)
        if content is None:
            schema = self.generator_class(urlconf=self.urlconf).get_schema(request=None, public=True)
            content = renderer.render(schema, renderer.media_type, {})
            self._rendered[renderer.media_type] = content
        content_type = f"{renderer.media_type}; charset={renderer.charset}" if renderer.charset else renderer.media_type
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'inline; filename="{self._get_filename(request, None)}"'
        return response
