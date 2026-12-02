from rest_framework import serializers

from products.surveys.backend.models import SurveyMatchType
from products.surveys.backend.site_snapshot import (
    DEVICE_VIEWPORTS,
    SnapshotDevice,
    SnapshotStatus,
    SnapshotUnavailableReason,
    UrlTarget,
    parse_url_match_type,
)

# The editor sends its survey's saved match type, and older surveys hold "contains" for icontains.
LEGACY_URL_MATCH_TYPES = {"contains": SurveyMatchType.ICONTAINS}


class UrlMatchTypeField(serializers.ChoiceField):
    def to_internal_value(self, data):
        return super().to_internal_value(LEGACY_URL_MATCH_TYPES.get(data, data))


class SiteSnapshotQuerySerializer(serializers.Serializer):
    device = serializers.ChoiceField(
        choices=SnapshotDevice.choices,
        help_text=(
            f"Which viewport to show. Desktop picks a page viewed in a window at least "
            f"{DEVICE_VIEWPORTS[SnapshotDevice.DESKTOP].min_width}px wide, mobile one at most "
            f"{DEVICE_VIEWPORTS[SnapshotDevice.MOBILE].max_width}px wide."
        ),
    )
    url = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "URL condition to use instead of the survey's saved one, for an editor with unsaved targeting. "
            "Empty means every page. Leave out to use the saved targeting."
        ),
    )
    url_match_type = UrlMatchTypeField(
        choices=SurveyMatchType.choices,
        required=False,
        help_text="How `url` matches a page URL. Defaults to `icontains`. Ignored without `url`.",
    )


class SiteStyleSerializer(serializers.Serializer):
    background_color = serializers.CharField(help_text="Hex color of the page surface behind its main content.")
    text_color = serializers.CharField(help_text="Hex color of the page's main text.")
    button_color = serializers.CharField(
        allow_null=True, help_text="Hex background color of the page's most prominent button. Null when none was found."
    )
    button_text_color = serializers.CharField(
        allow_null=True, help_text="Hex text color of that button. Null when no button was found."
    )
    button_border_radius = serializers.IntegerField(
        allow_null=True, help_text="Corner radius of that button in CSS pixels. Null when no button was found."
    )


class SiteSnapshotSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=SnapshotStatus.choices,
        help_text=(
            "`ready` when the snapshot image can be loaded, `rendering` while it is being created, "
            "`unavailable` when no snapshot can be shown. `unavailable_reason` says why."
        ),
    )
    unavailable_reason = serializers.ChoiceField(
        choices=SnapshotUnavailableReason.choices,
        allow_null=True,
        help_text=(
            "Why the status is `unavailable`, null otherwise. `replay_off`: the project does not record sessions. "
            "`page_urls_restricted`: the user cannot see page URLs. `rate_limited`: the project started too many "
            "snapshots this hour. `no_recording`: no desktop visit with a recording, on any page, in the last "
            "4 weeks. `recording_restricted`: the user cannot view the newest matching recording. "
            "`render_failed`: the snapshot image could not be created."
        ),
    )
    exported_asset_id = serializers.IntegerField(
        allow_null=True,
        help_text="ID of the exported image. Load it from the exports content endpoint once the status is `ready`.",
    )
    page_url = serializers.CharField(
        allow_null=True,
        help_text="URL of the page the snapshot shows. Null when the status is `unavailable`.",
    )
    viewport_width = serializers.IntegerField(
        allow_null=True,
        help_text="Width in CSS pixels of the browser window the snapshot was recorded in, to draw it at its real scale.",
    )
    site_style = SiteStyleSerializer(
        allow_null=True,
        help_text=(
            "Colors read from the snapshot's page, to suggest a survey appearance that matches the site. "
            "Null until the snapshot is ready, or when the page's colors could not be read."
        ),
    )


def url_target_of_query(query: dict) -> UrlTarget | None:
    if "url" not in query:
        return None
    return UrlTarget(
        url=query["url"],
        match_type=parse_url_match_type(query.get("url_match_type")),
    )
