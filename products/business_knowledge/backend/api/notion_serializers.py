import re

from rest_framework import serializers

from ..constants import DEFAULT_MAX_PAGES, NOTION_MAX_PAGES
from ..models import RefreshInterval
from .serializers import _NameValidationMixin

# A token goes into a request header, so it holds no whitespace or control characters.
_NOTION_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]+")


class CreateNotionSourceSerializer(_NameValidationMixin, serializers.Serializer):
    """
    POST payload for a Notion source. PostHog indexes every page that is shared with the integration in Notion.
    """

    name = serializers.CharField(
        max_length=255,
        help_text="Short human label for the source. Shown in the settings list and in agent citations.",
    )
    notion_token = serializers.CharField(
        max_length=512,
        write_only=True,
        help_text=(
            "Internal integration token from Notion. PostHog reads the pages and databases that are shared "
            "with this integration, and no others. The token is stored encrypted and is never returned."
        ),
    )
    refresh_interval = serializers.ChoiceField(
        choices=RefreshInterval.choices,
        required=False,
        default=RefreshInterval.MANUAL,
        help_text="How often to auto-refresh this source in the background. `manual` disables auto-refresh.",
    )
    always_include = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When true, this source's content is injected into every support reply prompt as general context.",
    )
    max_pages = serializers.IntegerField(
        required=False,
        default=DEFAULT_MAX_PAGES,
        min_value=1,
        max_value=NOTION_MAX_PAGES,
        help_text=(
            f"Max Notion pages to index, most recently edited first. A database row counts as a page. "
            f"Capped at {NOTION_MAX_PAGES}."
        ),
    )

    def validate_notion_token(self, value: str) -> str:
        value = value.strip()
        if not _NOTION_TOKEN_RE.fullmatch(value):
            raise serializers.ValidationError("Paste the integration token from Notion.")
        return value
