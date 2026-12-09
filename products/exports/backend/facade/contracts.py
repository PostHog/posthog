from enum import StrEnum

from pydantic import JsonValue

from posthog.dataclasses import frozen

# Set by the server when the creating request's credential lacks a product read scope; never by a client.
CREDENTIAL_DENIED_SCOPES_KEY = "credential_denied_scopes"

# The export formats a registered renderer produces, with the ffmpeg output format each one renders to.
RENDERED_EXPORT_FORMATS: dict[str, str] = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "image/gif": "gif",
}


class AssetRenderNotAllowedError(Exception):
    """The asset may not be rendered: its source authorization no longer holds."""


@frozen
class AssetRender:
    """An exported asset as a renderer needs it: where it renders to, from which context, and what it holds."""

    asset_id: int
    team_id: int
    export_format: str
    output_format: str
    export_context: dict[str, JsonValue]
    content_location: str | None
    is_system: bool


@frozen
class AssetRenderRequest:
    """A request to render an exported asset, passed to the renderer a product registered for its format."""

    asset_id: int
    team_id: int
    export_context: dict[str, JsonValue]
    workflow_id: str


@frozen
class AssetRenderEvent:
    """An export lifecycle event a renderer reports, such as "export started"."""

    event: str
    properties: dict[str, JsonValue]


class SourceAccess(StrEnum):
    """Whether a user may view the source an export renders, as the source's own product decides."""

    ALLOWED = "allowed"
    DENIED = "denied"
    # The product has no record to check the user against, such as a recording not yet saved as a row.
    UNKNOWN = "unknown"
