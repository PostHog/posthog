from datetime import datetime
from uuid import UUID

from django.db import models
from django.db.models import QuerySet


class ReplayVisionAdmissionBudget(models.Model):
    """A cached spend snapshot that admissions compare against, for one scanner or for a whole organization."""

    # No DB constraint on either key, because adding one locks the hot parent table; Django still cascades the delete.
    organization = models.ForeignKey(
        "posthog.Organization", on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    scanner = models.OneToOneField(
        "replay_vision.ReplayScanner",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
        help_text="The scanner whose spend this row caches. Null on the organization's own row.",
    )
    period_start = models.DateTimeField(
        help_text="Billing period the cached budget belongs to. A period mismatch forces a refresh.",
    )
    credit_limit = models.PositiveIntegerField(
        null=True,
        help_text="The scanner's or the organization's credit limit at the last refresh, null when none is set.",
    )
    # Signed like the retired scanner column that migration 0168 copied from, so that backfill could not fail on a value the column held.
    credits_used = models.IntegerField(
        help_text="Credits counted against the limit at the last refresh: settled receipts plus in-flight reservations.",
    )
    credits_since_refresh = models.PositiveIntegerField(
        default=0,
        help_text="Credits admitted since the last refresh. Every refresh resets it to the admitting cost, or zero on refusal.",
    )
    refreshed_at = models.DateTimeField(
        help_text="When the spend aggregates were last recomputed.",
    )

    class Meta:
        constraints = [
            # The scanner rows are unique through the one-to-one; this keeps one organization row beside them.
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(scanner__isnull=True),
                name="rv_admission_budget_unique_org_row",
            ),
        ]


def write_scanner_admission_budget(
    *,
    scanner_id: UUID,
    organization_id: UUID,
    credit_limit: int,
    period_start: datetime,
    credits_used: int,
    credits_since_refresh: int,
    refreshed_at: datetime,
) -> None:
    """Write a refreshed snapshot onto the scanner's budget row, creating the row on the first refresh."""
    values = {
        "organization_id": organization_id,
        "credit_limit": credit_limit,
        "period_start": period_start,
        "credits_used": credits_used,
        "credits_since_refresh": credits_since_refresh,
        "refreshed_at": refreshed_at,
    }
    # The caller's scanner row lock means no other refresh can create the row between this update and the insert.
    if not ReplayVisionAdmissionBudget.objects.filter(scanner_id=scanner_id).update(**values):
        ReplayVisionAdmissionBudget.objects.create(scanner_id=scanner_id, **values)


def org_admission_budget_row(organization_id: UUID) -> QuerySet[ReplayVisionAdmissionBudget]:
    """The organization's own budget row, which shares the table with its scanners' rows.

    Filter on `organization_id` through this, because a bare filter also matches and overwrites the scanner rows.
    """
    return ReplayVisionAdmissionBudget.objects.filter(organization_id=organization_id, scanner__isnull=True)
