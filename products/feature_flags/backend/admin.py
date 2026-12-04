from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from products.feature_flags.backend.models.feature_flag import FeatureFlag


@admin.register(FeatureFlag)
class FeatureFlagAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "key",
        "team_link",
        "created_at",
        "created_by",
    )
    list_display_links = ("id", "key")
    list_select_related = ("team", "team__organization")
    search_fields = ("id", "key", "team__name", "team__organization__name")
    autocomplete_fields = ("team", "created_by", "last_modified_by")
    # condition_ids too: the admin form turns an empty field into [] instead of NULL, which marks the flag as a
    # replication source.
    readonly_fields = ("usage_dashboard", "replica_of", "condition_ids")
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return FeatureFlag.objects_including_soft_deleted.all()

    @admin.display(description="Team")
    def team_link(self, flag: FeatureFlag):
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:posthog_team_change", args=[flag.team.pk]),
            flag.team.name,
        )
