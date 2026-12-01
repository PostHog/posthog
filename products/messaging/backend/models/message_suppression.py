from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class SuppressionSource(models.TextChoices):
    BOUNCE = "BOUNCE"
    MANUAL = "MANUAL"
    COMPLAINT = "COMPLAINT"


class MessageSuppression(TeamScopedRootMixin, UUIDModel):
    """
    Per-team list of email addresses we should not send to because they can't (or shouldn't)
    receive mail. Three ways an address lands here:

    - Automatically, when it soft-bounces (`Transient`) on `transient_bounce_count` consecutive
      sends without a successful delivery in between. A single soft bounce is not enough — the
      recipient server may just be briefly down — so we count and only suppress once the count
      crosses a configurable threshold. Any successful delivery resets the count.
    - Automatically, when the recipient reports a message as spam and the mailbox provider
      relays the complaint through the SES webhook. A single complaint suppresses immediately.
    - Manually, when a user adds it in the Suppression list UI.

    The pre-send path consults this list (see the Node `EmailSuppressionService`) and skips
    matching recipients. Transactional messages skip only addresses that hard-bounced, because
    only a hard bounce proves the address can't receive mail. A complaint, a manual entry or a
    run of soft bounces (for example a full inbox) still lets transactional messages through.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    deleted = models.BooleanField(default=False)

    identifier = models.CharField(max_length=512)

    source = models.CharField(max_length=16, choices=SuppressionSource.choices, default=SuppressionSource.BOUNCE)
    reason = models.TextField(null=True, blank=True)

    transient_bounce_count = models.IntegerField(default=0)
    last_bounce_at = models.DateTimeField(null=True, blank=True)
    transient_bounce_event_ids = ArrayField(models.CharField(max_length=128), null=True, blank=True)
    last_bounce_diagnostic = models.TextField(null=True, blank=True)
    hard_bounced_at = models.DateTimeField(null=True, blank=True)

    suppressed = models.BooleanField(default=False)
    suppressed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = (
            "team",
            "identifier",
        )
        db_table = "posthog_messagesuppression"
        indexes = [
            models.Index(
                fields=["team", "-updated_at"],
                name="pmsg_supp_active_by_updated",
                condition=Q(suppressed=True, deleted=False),
            ),
        ]

    def __str__(self) -> str:
        return f"Suppression for {self.identifier}"
