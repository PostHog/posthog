from django.contrib.postgres.fields import ArrayField
from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class MessagingNoticeEpisode(TeamScopedRootMixin, UUIDModel):
    """One stretch of time a resource keeps failing, from its first report until it recovers."""

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "kind", "resource_id"],
                condition=models.Q(closed_at__isnull=True),
                name="unique_open_messaging_notice_episode",
            ),
        ]

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    kind = models.CharField(max_length=64)
    resource_id = models.CharField(max_length=200)
    signature = models.TextField(default="")
    notices_sent = models.PositiveIntegerField(default=0)
    opened_at = models.DateTimeField(auto_now_add=True)
    last_notified_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # Who the current notice reached, so a person who becomes eligible later gets it without a repeat for the rest.
    notified_user_ids = ArrayField(models.IntegerField(), default=list)


class MessagingNotice(TeamScopedRootMixin, UUIDModel):
    """One notice the module sent, failure or sender notice, so its effect can be measured per resource."""

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "campaign_key"],
                condition=~models.Q(campaign_key=""),
                name="unique_messaging_notice_campaign_key",
            ),
        ]

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    episode = models.ForeignKey(MessagingNoticeEpisode, on_delete=models.CASCADE, null=True, related_name="+")
    kind = models.CharField(max_length=64)
    resource_id = models.CharField(max_length=200)
    campaign_key = models.CharField(max_length=128, default="", blank=True)
    sent_at = models.DateTimeField(auto_now_add=True)


class MessagingFailureDigest(UUIDModel):
    """A person's one failure email of a UTC day, across all their projects. Sending it claims the row."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "digest_date"], name="unique_messaging_failure_digest_per_day"),
        ]
        indexes = [
            models.Index(
                fields=["digest_date"],
                condition=models.Q(sent_at__isnull=True),
                name="messaging_digest_unsent",
            ),
        ]

    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    digest_date = models.DateField()
    sent_at = models.DateTimeField(null=True, blank=True)


class MessagingFailureDigestEntry(TeamScopedRootMixin, UUIDModel):
    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["digest", "episode", "notice_number"], name="unique_messaging_digest_entry_per_notice"
            ),
        ]

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    digest = models.ForeignKey(MessagingFailureDigest, on_delete=models.CASCADE, related_name="entries")
    episode = models.ForeignKey(MessagingNoticeEpisode, on_delete=models.CASCADE, related_name="+")
    notice_number = models.PositiveIntegerField()
    kind = models.CharField(max_length=64)
    resource_name = models.CharField(max_length=400)
    failed = models.PositiveIntegerField(null=True, blank=True)
    total = models.PositiveIntegerField(null=True, blank=True)
    window_hours = models.PositiveIntegerField()
    fix_url = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
