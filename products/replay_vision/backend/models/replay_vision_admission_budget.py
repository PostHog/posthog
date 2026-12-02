from typing import Any
from uuid import UUID

from django.db import models
from django.db.models import OuterRef, Subquery

from products.replay_vision.backend.models.replay_scanner import ReplayScanner

# Each budget column and the scanner column it copies while the scanner row is still the source of truth.
SCANNER_ADMISSION_COLUMNS = {
    "credits_used": "admission_budget_used",
    "refreshed_at": "admission_budget_refreshed_at",
    "period_start": "admission_budget_period_start",
    "credits_since_refresh": "admission_credits_since_refresh",
}


class ReplayVisionAdmissionBudget(models.Model):
    """A cached spend snapshot that admissions compare against, for one scanner or for a whole organization."""

    # No DB constraint: adding one locks posthog_organization, a hot table. Django still cascades the delete.
    organization = models.ForeignKey(
        "posthog.Organization", on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    # No DB constraint: adding one locks the scanner table, which every admission writes. Django still cascades the delete.
    scanner = models.OneToOneField(
        "replay_vision.ReplayScanner",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
        help_text="The scanner whose credit limit this row caches. Null on the organization's own row.",
    )
    period_start = models.DateTimeField(
        null=True,
        help_text="Billing period the cached budget belongs to. A period mismatch forces a refresh.",
    )
    credit_limit = models.PositiveIntegerField(
        null=True,
        help_text="The scanner's or the organization's credit limit at the last refresh, null when none is set.",
    )
    # Signed like the scanner column it copies, so a copy can never fail on a value that column accepts.
    credits_used = models.IntegerField(
        null=True,
        help_text="Credits counted against the limit at the last refresh: settled receipts plus in-flight reservations.",
    )
    credits_since_refresh = models.PositiveIntegerField(
        default=0,
        help_text="Credits admitted since the last refresh. Every refresh resets it to the admitting cost, or zero on refusal.",
    )
    refreshed_at = models.DateTimeField(
        null=True,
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


def copy_scanner_admission_budget(scanner_id: UUID) -> None:
    """Copy the scanner's admission columns onto its budget row, if it has one.

    Copies every column rather than the admitted increment, so a row that a previous release left behind
    is corrected by the next admission. The caller must already hold the scanner row lock, which keeps
    the lock order scanner first, then budget row, the same order a scanner delete takes them in.
    """
    scanner = ReplayScanner.all_origins.filter(pk=OuterRef("scanner_id"))
    ReplayVisionAdmissionBudget.objects.filter(scanner_id=scanner_id).update(
        **{column: Subquery(scanner.values(source)[:1]) for column, source in SCANNER_ADMISSION_COLUMNS.items()}
    )


def write_scanner_admission_budget(
    scanner_id: UUID, organization_id: UUID, credit_limit: int, scanner_values: dict[str, Any]
) -> None:
    """Write a refreshed snapshot onto the scanner's budget row, creating the row on the first refresh."""
    values = {
        "organization_id": organization_id,
        "credit_limit": credit_limit,
        **{column: scanner_values[source] for column, source in SCANNER_ADMISSION_COLUMNS.items()},
    }
    # Updated before inserted, because an upsert would take a sequence value on every refresh; the caller's scanner row lock means no other refresh can create the row in between.
    if not ReplayVisionAdmissionBudget.objects.filter(scanner_id=scanner_id).update(**values):
        ReplayVisionAdmissionBudget.objects.create(scanner_id=scanner_id, **values)
