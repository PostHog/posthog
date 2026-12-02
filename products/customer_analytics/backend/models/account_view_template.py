from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from products.customer_analytics.backend.facade.enums import AccountViewEngine


class AccountViewTemplate(TeamScopedRootMixin, UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    name = models.CharField(max_length=400)
    description = models.TextField(blank=True, default="")
    engine = models.CharField(max_length=32, choices=AccountViewEngine.choices)
    content = models.JSONField()
    # A role of the team's organization, which lives in another product, so no foreign key. Null means every member.
    role_id = models.UUIDField(null=True, blank=True)
    created_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        db_index=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["team", "name"], name="ca_account_view_template_idx")]
