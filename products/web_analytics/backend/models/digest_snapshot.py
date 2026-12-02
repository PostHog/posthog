from django.db import models

from posthog.models.scoping.manager import EnvironmentScopedManager


class WebAnalyticsDigestSnapshot(models.Model):
    pk = models.CompositePrimaryKey("team_id", "period_end")
    team_id = models.BigIntegerField()
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    anchor = models.DateTimeField()
    overview = models.JSONField()
    top_pages = models.JSONField()
    top_sources = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    objects = EnvironmentScopedManager()

    class Meta:
        db_table = "web_analytics_digest_snapshot"
        indexes = [models.Index(fields=["period_end"], name="wa_digest_snapshot_end_idx")]
