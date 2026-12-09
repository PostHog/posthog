"""Remove the label from each flag dependency stored in feature flag filters.

A flag dependency's label holds the depended-on flag's key. Every reader of the dependent flag can read
its filters, including a member whom access control denies the depended-on flag. `FeatureFlag.save()`
drops the label, and this command removes the labels that rows stored before that.

The command writes with `QuerySet.update`, so no flag version changes, no activity entry is written and no
signal fires. The flags caches keep the label until the team's next flag change or until the scheduled
verify-and-fix task rewrites the entry as a field mismatch. They need no earlier refresh for access, because
the SDK definitions payload carries the key of every flag in the project.
"""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import router
from django.db.models import TextField
from django.db.models.functions import Cast

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels
from products.feature_flags.backend.models.feature_flag import FeatureFlag

WRITE_ATTEMPTS = 3


class Command(BaseCommand):
    help = "Remove the label from each flag dependency stored in feature flag filters."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Count the flags to change without writing.")
        parser.add_argument("--batch-size", type=int, default=1000, help="Flags to read per query.")
        parser.add_argument("--start-after-id", type=int, default=0, help="Resume after this flag id.")

    def handle(self, *args: Any, dry_run: bool, batch_size: int, start_after_id: int, **options: Any) -> None:
        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1")
        flags = FeatureFlag.objects_including_soft_deleted
        # Only a flag whose filters hold a flag dependency can change. The database applies this filter.
        # The filters of other flags never reach Python.
        candidates = flags.annotate(filters_text=Cast("filters", TextField())).filter(
            filters_text__contains='"type": "flag"'
        )
        last_id = start_after_id
        scanned = changed = skipped = 0
        while True:
            rows = list(candidates.filter(id__gt=last_id).order_by("id").values_list("id", "filters")[:batch_size])
            if not rows:
                break
            for flag_id, filters in rows:
                for _ in range(WRITE_ATTEMPTS):
                    stripped = without_flag_dependency_labels(filters)
                    if stripped == filters:
                        break
                    # The filter on the read value leaves alone a row that another writer changed after the read.
                    if dry_run or flags.filter(id=flag_id, filters=filters).update(filters=stripped):
                        changed += 1
                        break
                    # A writer that does not call FeatureFlag.save() keeps the label, so the row is read again.
                    # A read replica can still hold the value that the update refused.
                    filters = (
                        flags.using(router.db_for_write(FeatureFlag))
                        .filter(id=flag_id)
                        .values_list("filters", flat=True)
                        .first()
                    )
                else:
                    skipped += 1
            scanned += len(rows)
            last_id = rows[-1][0]
            self.stdout.write(f"scanned={scanned} changed={changed} skipped={skipped} last_id={last_id}")
        self.stdout.write(
            f"Done{' (dry run)' if dry_run else ''}: scanned={scanned} changed={changed} skipped={skipped}"
        )
