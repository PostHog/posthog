from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class AccountScoutReportLink(TeamScopedRootMixin, UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    account = models.ForeignKey("customer_analytics.Account", on_delete=models.CASCADE, related_name="+")
    report_id = models.UUIDField()
    published_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "account", "report_id"], name="unique_ca_account_scout_report")
        ]
        indexes = [
            models.Index(fields=["team", "account", "-published_at", "-report_id"], name="ca_scout_report_page_idx"),
            models.Index(fields=["report_id"], name="ca_scout_report_id_idx"),
        ]
