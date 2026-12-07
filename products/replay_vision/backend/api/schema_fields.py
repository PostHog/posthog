"""JSON fields whose OpenAPI shape comes from the scanner schemas, so the generated types carry the real structure."""

from drf_spectacular.utils import extend_schema_field
from pydantic import RootModel
from rest_framework import serializers

from products.replay_vision.backend.temporal.types import AnyScannerOutput


class ScannerModelOutput(RootModel[AnyScannerOutput]):
    pass


@extend_schema_field(ScannerModelOutput)  # type: ignore[arg-type]  # Supported by the Pydantic schema extension.
class ScannerModelOutputField(serializers.JSONField):
    """The validated output an observation stored, one shape per `scanner_type`."""
