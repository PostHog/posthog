from django.db import models


class OrganizationEntitlementChange(models.Model):
    # Avoid a migration lock on the hot organization table; Django still cascades deletes.
    organization = models.ForeignKey(
        "posthog.Organization", on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    version = models.PositiveIntegerField()
    features = models.JSONField(default=list)
    changed_keys = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "version"], name="organization_entitlement_change_version_unique"
            )
        ]
