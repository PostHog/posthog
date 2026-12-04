"""Clear stored sentiment labels so the sentiment run scores them again with the current labeler.

The stored labels hold no model output to relabel from, so relabeling means scoring again: the sentiment run's
backlog picks up every check without a label, and every brand row without one, from its backlog window. Rows older
than that window are left alone, because nothing would score them again.
"""

from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from posthog.dataclasses import frozen

from products.aeo.backend.facade.contracts import BrandKind
from products.aeo.backend.models import AEOCheckBrand, AEOCitationCheck
from products.aeo.backend.stored_results import bump_data_version_on_commit
from products.aeo.backend.temporal.brand_sentiment import BACKLOG_WINDOW

DEFAULT_BATCH_SIZE = 500


@frozen
class ClearedSentiment:
    checks: int
    brand_rows: int


def clear_sentiment(
    team_id: int,
    *,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    dry_run: bool = False,
) -> ClearedSentiment:
    """Clear the own brand's labels on the team's checks and the other brands' labels on its brand rows, from
    `since` (never before the backlog window) to `until`, one page per transaction.

    A cleared row leaves the filter, so a run that stops part way resumes by running again. Running it twice
    clears twice, and the model scores the same text the same way, so the labels come back the same."""
    window_start = timezone.now() - BACKLOG_WINDOW
    start = max(since, window_start) if since else window_start
    checks = AEOCitationCheck.objects.for_team(team_id).filter(created_at__gte=start, brand_sentiment__isnull=False)
    # Unscorable rows are cleared too: the sentence picking may have changed, and marking one again needs no model.
    brand_rows = (
        AEOCheckBrand.objects.for_team(team_id)
        .filter(created_at__gte=start, sentiment__isnull=False)
        .exclude(brand__kind=BrandKind.OWN)
    )
    if until:
        checks = checks.filter(created_at__lt=until)
        brand_rows = brand_rows.filter(created_at__lt=until)
    if dry_run:
        return ClearedSentiment(checks=checks.count(), brand_rows=brand_rows.count())
    return ClearedSentiment(
        checks=_clear_pages(
            team_id,
            checks,
            AEOCitationCheck.objects.for_team(team_id),
            {"brand_sentiment": None, "brand_sentiment_score": None, "brand_sentiment_sentences": None},
            batch_size,
        ),
        brand_rows=_clear_pages(
            team_id,
            brand_rows,
            AEOCheckBrand.objects.for_team(team_id),
            {"sentiment": None, "sentiment_score": None},
            batch_size,
        ),
    )


def _clear_pages(
    team_id: int, labeled: QuerySet, table: QuerySet, cleared_fields: dict[str, None], batch_size: int
) -> int:
    cleared = 0
    while True:
        with transaction.atomic():
            ids = list(labeled.order_by("created_at", "id").values_list("id", flat=True)[:batch_size])
            if not ids:
                return cleared
            cleared += table.filter(id__in=ids).update(**cleared_fields)
            bump_data_version_on_commit(team_id)
