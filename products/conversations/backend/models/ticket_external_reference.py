from __future__ import annotations

from django.conf import settings
from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from .ticket import Ticket


class TicketExternalReference(TeamScopedRootMixin, UUIDModel):
    """An issue in an external tracker (GitHub, GitLab, Linear or Jira) linked to a support ticket."""

    EXTERNAL_ID_MAX_LENGTH = 300
    URL_MAX_LENGTH = 2048

    class Provider(models.TextChoices):
        GITHUB = "github", "GitHub"
        GITLAB = "gitlab", "GitLab"
        LINEAR = "linear", "Linear"
        JIRA = "jira", "Jira"

    # db_constraint=False on the hot-table FKs (team, user) so CreateModel takes no lock
    # on posthog_team / posthog_user; app-level enforcement is enough here.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # The unique (ticket, url) index serves lookups by ticket, so the FK needs no index of its own.
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, db_index=False, related_name="external_references")
    # A string reference, not a foreign key, because integration rows move to a separate service.
    # The link stays readable after the team disconnects the integration.
    integration_reference = models.CharField(max_length=64, null=True, blank=True)
    provider = models.CharField(max_length=20, choices=Provider.choices)
    external_context = models.JSONField(default=dict)
    external_id = models.CharField(max_length=EXTERNAL_ID_MAX_LENGTH)
    url = models.URLField(max_length=URL_MAX_LENGTH)
    title = models.CharField(max_length=500, blank=True, default="")
    # An agent's choice to show this pull request to the customer of the ticket. The project setting
    # that shares every linked pull request applies on top of it.
    shared_with_customer = models.BooleanField(default=False, db_default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_conversations_ticket_external_reference"
        constraints = [
            models.UniqueConstraint(fields=["ticket", "url"], name="conv_ticket_ext_ref_unique_url"),
        ]

    def __str__(self) -> str:
        return f"{self.external_id} on ticket {self.ticket_id}"
