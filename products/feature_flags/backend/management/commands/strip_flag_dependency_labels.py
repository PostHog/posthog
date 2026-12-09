"""Remove the label from each flag dependency stored in feature flag filters.

A flag dependency's label holds the depended-on flag's key. Every reader of the dependent flag can read
its filters, including a member whom access control denies the depended-on flag. `FeatureFlag.save()`
drops the label, and this command removes the labels that rows stored before that.

The command writes with `QuerySet.update`, so no flag version changes, no activity entry is written and no
signal fires. The flags caches keep the label until the team's next flag change. They need no refresh for
access, because the SDK definitions payload carries the key of every flag in the project. The cache verifier
reports the difference as a field mismatch, and `verify_flags_cache --fix` rewrites those entries.

Run this command before `strip_flag_keys_from_activity_log`. A save of a flag that still stores a label logs
that label as the previous value of `filters`, and only the activity log command removes it there.
"""

from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db.models import TextField
from django.db.models.functions import Cast

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels
from products.feature_flags.backend.models.feature_flag import FeatureFlag


class Command(BaseCommand):
    help = "Remove the label from each flag dependency stored in feature flag filters."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Count the flags to change without writing.")
        parser.add_argument("--batch-size", type=int, default=1000, help="Flags to read per query.")
        parser.add_argument("--start-after-id", type=int, default=0, help="Resume after this flag id.")

    def handle(self, *args: Any, dry_run: bool, batch_size: int, start_after_id: int, **options: Any) -> None:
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
                stripped = without_flag_dependency_labels(filters)
                if stripped == filters:
                    continue
                # The filter on the read value skips a row that a user saved after the read.
                # That save went through FeatureFlag.save(), which already dropped the label.
                if dry_run or flags.filter(id=flag_id, filters=filters).update(filters=stripped):
                    changed += 1
                else:
                    skipped += 1
            scanned += len(rows)
            last_id = rows[-1][0]
            self.stdout.write(f"scanned={scanned} changed={changed} skipped={skipped} last_id={last_id}")
        self.stdout.write(
            f"Done{' (dry run)' if dry_run else ''}: scanned={scanned} changed={changed} skipped={skipped}"
        )
