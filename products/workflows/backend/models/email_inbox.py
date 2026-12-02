import secrets

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


def generate_local_part() -> str:
    # The address is the only thing that lets mail in, so it must be unguessable.
    return secrets.token_hex(16)


class EmailInbox(TeamScopedRootMixin, UUIDModel):
    """An address on PostHog's inbound domain that a project, or an agent working for it, receives mail at."""

    class Meta:
        constraints = [models.UniqueConstraint(fields=["local_part"], name="unique_email_inbox_local_part")]

    # db_constraint=False: a real FK constraint to a hot table takes a parent-table lock on creation.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    local_part = models.CharField(max_length=64, default=generate_local_part)
    name = models.CharField(max_length=200, blank=True, default="")
    # Addresses ("ops@acme.com") or domains ("acme.com"). Empty takes mail from anyone.
    allowed_senders = ArrayField(models.CharField(max_length=320), default=list, db_default=[], blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )

    @property
    def address(self) -> str:
        return f"{self.local_part}@{settings.WORKFLOWS_INBOUND_EMAIL_DOMAIN}"

    def __str__(self) -> str:
        return f"EmailInbox {self.team_id}/{self.local_part}"


class ReceivedEmail(TeamScopedRootMixin, UUIDModel):
    """One mail delivered to an inbox. The body is untrusted: anyone can send to the address."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["inbox", "ses_message_id"], name="unique_received_email_ses_message"),
        ]
        indexes = [
            models.Index(fields=["inbox", "-received_at"], name="received_email_inbox_time_idx"),
            # Pollers page through an inbox by ID.
            models.Index(fields=["inbox", "id"], name="received_email_inbox_id_idx"),
            # The daily cap counts a project's mail by created_at.
            models.Index(fields=["team", "created_at"], name="received_email_team_time_idx"),
        ]

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    inbox = models.ForeignKey(EmailInbox, on_delete=models.CASCADE, related_name="emails")
    ses_message_id = models.CharField(max_length=200)
    from_address = models.CharField(max_length=320)
    from_name = models.CharField(max_length=200, blank=True, default="")
    subject = models.CharField(max_length=998, blank=True, default="")
    text_body = models.TextField(blank=True, default="")
    verdicts = models.JSONField(
        default=dict,
        blank=True,
        help_text="SES's spf, dkim, dmarc, spam and virus verdicts, each PASS, FAIL, GRAY or PROCESSING_FAILED.",
    )
    received_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"ReceivedEmail {self.inbox_id}/{self.ses_message_id}"
