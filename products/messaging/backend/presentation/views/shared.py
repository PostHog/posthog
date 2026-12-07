"""Small view helpers shared across messaging presentation viewsets."""

from drf_spectacular.utils import OpenApiParameter
from rest_framework.exceptions import PermissionDenied

from posthog.scopes.catalog import APIScopeObject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType

MAX_LOOKUP_IDENTIFIERS = 50
MAX_IDENTIFIER_LENGTH = 512


def require_email_log_access(team_id: int, resources: tuple[APIScopeObject, ...], *, label: str) -> None:
    # Session users skip API scopes, and access control checks only the hog_flow scope_object.
    for resource in resources:
        if not authorization.check(
            resource=Resource(type=ResourceType(resource), project_id=team_id), action=Action.VIEW
        ):
            raise PermissionDenied(f"You need access to {resource} data to see {label}.")


def identifiers_query_parameter(description: str) -> OpenApiParameter:
    # Generated clients repeat an array's key only when the spec marks it exploded, and the query serializer's own
    # parameter carries no explode, so views attach this one outside @validated_request.
    return OpenApiParameter(
        name="identifiers",
        type={
            "type": "array",
            "items": {"type": "string", "maxLength": MAX_IDENTIFIER_LENGTH},
            "maxItems": MAX_LOOKUP_IDENTIFIERS,
        },
        location=OpenApiParameter.QUERY,
        required=False,
        explode=True,
        description=description,
    )
